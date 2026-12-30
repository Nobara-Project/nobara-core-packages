/*
    SPDX-FileCopyrightText: 2026 Nobara Project
    SPDX-License-Identifier: GPL-2.0-or-later

    One panel button that opens Plasma's logout screen (sleep, restart, shut
    down, log out), like KDE's Lock/Logout widget with only that action, but
    with the symbolic power icon: monochrome, in the colour scheme's text
    colour, so it suits dark and light themes.
*/
import QtQuick
import QtQuick.Layouts
import org.kde.plasma.plasmoid
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.private.sessions as Sessions
import org.kde.kirigami as Kirigami

PlasmoidItem {
    id: root

    Plasmoid.icon: "system-shutdown-symbolic"
    Plasmoid.title: i18n("Leave")
    toolTipMainText: i18n("Leave")
    toolTipSubText: i18n("Sleep, restart, shut down or log out")
    preferredRepresentation: fullRepresentation
    Plasmoid.backgroundHints: PlasmaCore.Types.NoBackground

    readonly property Sessions.SessionManagement session: Sessions.SessionManagement {}

    function prompt(): void {
        session.requestLogoutPrompt()
    }

    Component.onCompleted: Plasmoid.activated.connect(prompt)

    fullRepresentation: MouseArea {
        id: button

        readonly property bool vertical: Plasmoid.formFactor === PlasmaCore.Types.Vertical
        Layout.minimumWidth: vertical ? -1 : height
        Layout.minimumHeight: vertical ? width : -1
        Layout.preferredWidth: Layout.minimumWidth
        Layout.preferredHeight: Layout.minimumHeight

        hoverEnabled: true
        activeFocusOnTab: true
        Accessible.role: Accessible.Button
        Accessible.name: root.toolTipMainText
        Accessible.description: root.toolTipSubText
        Keys.onReturnPressed: root.prompt()
        Keys.onSpacePressed: root.prompt()
        onClicked: root.prompt()

        Kirigami.Icon {
            // Sized so the power symbol matches the system tray's symbols
            // (15 px in a 21 px box at the default scale), whatever the
            // panel height. Not rounded to a standard icon size: Papirus
            // draws this icon at 16, 22 and 24 px with different padding,
            // and only 21 px gives a symbol the tray's size.
            anchors.centerIn: parent
            width: Math.min(Math.round(Kirigami.Units.iconSizes.smallMedium * 21 / 22), parent.width, parent.height)
            height: width
            roundToIconSize: false
            source: Plasmoid.icon
            active: button.containsMouse || button.activeFocus
        }
    }
}
