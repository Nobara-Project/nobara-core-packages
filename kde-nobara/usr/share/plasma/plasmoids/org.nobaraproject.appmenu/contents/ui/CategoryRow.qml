/*
    SPDX-FileCopyrightText: 2026 Nobara Project
    SPDX-License-Identifier: GPL-2.0-or-later
*/
import QtQuick
import QtQuick.Layouts
import org.kde.plasma.components as PC3
import org.kde.kirigami as Kirigami

// A category in the left column: icon and name; tinted when selected.
MouseArea {
    id: row

    property alias text: label.text
    property var iconName
    property bool selected: false

    implicitHeight: Math.round(Kirigami.Units.gridUnit * 2)
    hoverEnabled: true
    cursorShape: Qt.PointingHandCursor

    Rectangle {
        anchors.fill: parent
        radius: Kirigami.Units.cornerRadius
        color: row.selected ? Qt.alpha(Kirigami.Theme.highlightColor, 0.18)
             : row.containsMouse ? Qt.alpha(Kirigami.Theme.textColor, 0.12)
             : "transparent"
    }

    RowLayout {
        anchors.fill: parent
        anchors.leftMargin: Kirigami.Units.smallSpacing * 2
        anchors.rightMargin: Kirigami.Units.smallSpacing * 2
        spacing: Kirigami.Units.smallSpacing * 2

        Kirigami.Icon {
            Layout.preferredWidth: Kirigami.Units.iconSizes.smallMedium
            Layout.preferredHeight: Kirigami.Units.iconSizes.smallMedium
            source: row.iconName
        }
        PC3.Label {
            id: label
            Layout.fillWidth: true
            elide: Text.ElideRight
            font.weight: row.selected ? Font.DemiBold : Font.Normal
        }
    }
}
