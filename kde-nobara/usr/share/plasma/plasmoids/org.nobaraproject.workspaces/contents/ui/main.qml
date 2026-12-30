/*
    SPDX-FileCopyrightText: Nobara Project
    SPDX-License-Identifier: GPL-2.0-or-later
*/

// Workspaces as Tessel's bar shows them: a small dot for each workspace,
// the current one a wider pill in the accent colour, amber when a window
// there wants attention. Click a dot to go to that workspace; its name is
// in the tooltip.

import QtQuick
import QtQuick.Layouts
import QtQuick.Window
import org.kde.plasma.plasmoid
import org.kde.plasma.core as PlasmaCore
import org.kde.kirigami as Kirigami
import org.kde.taskmanager as TaskManager
import org.kde.plasma.workspace.dbus as DBus

PlasmoidItem {
    id: root

    readonly property bool vertical: Plasmoid.formFactor === PlasmaCore.Types.Vertical

    // Tessel's sizes, at Tessel's scale (gridUnit 18 at the default font).
    readonly property real scaleFactor: Kirigami.Units.gridUnit / 18
    function px(value: real): int {
        return Math.max(1, Math.round(value * scaleFactor))
    }
    readonly property int dotSize: px(8)
    readonly property int pillLength: px(24)
    readonly property int padding: px(4)
    readonly property int spacing: px(1)
    readonly property int animationDuration: 160
    readonly property color urgentColor: "#e3b66b"

    // The accent, made bright enough to stand out on a dark panel the way
    // Tessel brightens its own: saturation at least 0.45, lightness kept
    // between 0.55 and 0.72. On a light panel the accent is used as it is.
    readonly property color activeColor: {
        const accent = Kirigami.Theme.highlightColor
        if (Kirigami.Theme.backgroundColor.hslLightness >= 0.5) {
            return accent
        }
        return Qt.hsla(accent.hslHue < 0 ? 0 : accent.hslHue,
                       Math.max(accent.hslSaturation, 0.45),
                       Math.min(Math.max(accent.hslLightness, 0.55), 0.72), 1)
    }

    Plasmoid.backgroundHints: PlasmaCore.Types.NoBackground
    preferredRepresentation: fullRepresentation

    TaskManager.VirtualDesktopInfo {
        id: desktops
    }

    TaskManager.ActivityInfo {
        id: activities
    }

    // KWin can keep a current workspace for each screen; show this screen's.
    property int currentRevision: 0
    readonly property var currentDesktop: {
        currentRevision
        const byScreen = desktops.currentDesktopByScreenName(root.Screen.name)
        return byScreen !== undefined && byScreen !== null && String(byScreen) !== ""
            ? byScreen : desktops.currentDesktop
    }
    Connections {
        target: desktops
        function onCurrentDesktopChanged(): void {
            root.currentRevision++
        }
        function onCurrentDesktopForScreenChanged(screenName: string): void {
            root.currentRevision++
        }
    }

    function activate(desktopId: var): void {
        DBus.SessionBus.asyncCall({
            "service": "org.kde.KWin",
            "path": "/VirtualDesktopManager",
            "iface": "org.freedesktop.DBus.Properties",
            "member": "Set",
            "arguments": ["org.kde.KWin.VirtualDesktopManager", "current",
                          new DBus.variant(String(desktopId))],
        })
    }

    // Workspaces that have a window asking for attention.
    property var urgentDesktops: ({})
    TaskManager.TasksModel {
        id: tasks
        groupMode: TaskManager.TasksModel.GroupDisabled
        filterByVirtualDesktop: false
        filterByScreen: false
        filterByActivity: true
        activity: activities.currentActivity
        onDataChanged: Qt.callLater(root.refreshUrgent)
        onCountChanged: Qt.callLater(root.refreshUrgent)
    }
    function refreshUrgent(): void {
        const urgent = {}
        for (let row = 0; row < tasks.count; ++row) {
            const index = tasks.makeModelIndex(row)
            if (!tasks.data(index, TaskManager.AbstractTasksModel.IsDemandingAttention)
                    || tasks.data(index, TaskManager.AbstractTasksModel.IsOnAllVirtualDesktops)) {
                continue
            }
            for (const id of tasks.data(index, TaskManager.AbstractTasksModel.VirtualDesktops) || []) {
                urgent[String(id)] = true
            }
        }
        urgentDesktops = urgent
    }

    fullRepresentation: Item {
        id: strip

        Layout.minimumWidth: root.vertical ? -1 : dots.implicitWidth
        Layout.preferredWidth: root.vertical ? -1 : dots.implicitWidth
        Layout.maximumWidth: root.vertical ? -1 : dots.implicitWidth
        Layout.minimumHeight: root.vertical ? dots.implicitHeight : -1
        Layout.preferredHeight: root.vertical ? dots.implicitHeight : -1
        Layout.maximumHeight: root.vertical ? dots.implicitHeight : -1
        Layout.fillHeight: !root.vertical
        Layout.fillWidth: root.vertical

        Grid {
            id: dots
            anchors.centerIn: parent
            rows: root.vertical ? -1 : 1
            columns: root.vertical ? 1 : -1
            spacing: root.spacing

            Repeater {
                model: desktops.desktopIds

                delegate: PlasmaCore.ToolTipArea {
                    id: dot

                    required property var modelData
                    required property int index

                    readonly property string desktopId: String(modelData)
                    readonly property string name: desktops.desktopNames[index] || i18n("Workspace %1", index + 1)
                    readonly property bool current: desktopId === String(root.currentDesktop)
                    readonly property bool urgent: !current && root.urgentDesktops[desktopId] === true
                    readonly property int markLength: current ? root.pillLength : root.dotSize

                    // The whole panel thickness is clickable; the mark is
                    // drawn in the middle.
                    width: root.vertical ? strip.width : markLength + 2 * root.padding
                    height: root.vertical ? markLength + 2 * root.padding : strip.height

                    mainText: name
                    subText: current ? i18n("Current workspace") : ""

                    Behavior on width {
                        enabled: !root.vertical
                        NumberAnimation { duration: root.animationDuration; easing.type: Easing.OutQuad }
                    }
                    Behavior on height {
                        enabled: root.vertical
                        NumberAnimation { duration: root.animationDuration; easing.type: Easing.OutQuad }
                    }

                    Accessible.role: Accessible.Button
                    Accessible.name: current ? i18n("%1, current", name) : name
                    Accessible.onPressAction: root.activate(desktopId)

                    MouseArea {
                        id: mouse
                        anchors.fill: parent
                        hoverEnabled: true
                        acceptedButtons: Qt.LeftButton
                        onClicked: root.activate(dot.desktopId)
                    }

                    Rectangle {
                        anchors.centerIn: parent
                        width: root.vertical ? root.dotSize : dot.markLength
                        height: root.vertical ? dot.markLength : root.dotSize
                        radius: root.dotSize / 2
                        color: dot.urgent ? root.urgentColor
                             : dot.current ? root.activeColor
                             : Qt.alpha(Kirigami.Theme.textColor, mouse.containsMouse ? 0.65 : 0.38)

                        Behavior on width {
                            NumberAnimation { duration: root.animationDuration; easing.type: Easing.OutQuad }
                        }
                        Behavior on height {
                            NumberAnimation { duration: root.animationDuration; easing.type: Easing.OutQuad }
                        }
                        Behavior on color {
                            ColorAnimation { duration: root.animationDuration }
                        }
                    }
                }
            }
        }
    }
}
