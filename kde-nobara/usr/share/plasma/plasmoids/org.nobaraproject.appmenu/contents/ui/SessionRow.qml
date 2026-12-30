/*
    SPDX-FileCopyrightText: 2026 Nobara Project
    SPDX-License-Identifier: GPL-2.0-or-later
*/
import QtQuick
import QtQuick.Layouts
import org.kde.plasma.components as PC3
import org.kde.kirigami as Kirigami

// A session or power action: icon, title and a muted line saying what it does.
MouseArea {
    id: row

    property string title
    property string detail
    property string iconName

    implicitHeight: content.implicitHeight + Kirigami.Units.smallSpacing * 2
    hoverEnabled: true
    cursorShape: Qt.PointingHandCursor
    activeFocusOnTab: true
    Accessible.role: Accessible.Button
    Accessible.name: title
    Accessible.description: detail
    Keys.onReturnPressed: clicked(null)
    Keys.onEnterPressed: clicked(null)
    Keys.onSpacePressed: clicked(null)

    Rectangle {
        anchors.fill: parent
        radius: Kirigami.Units.cornerRadius
        color: row.pressed ? Qt.alpha(Kirigami.Theme.highlightColor, 0.24)
             : row.activeFocus ? Qt.alpha(Kirigami.Theme.highlightColor, 0.16)
             : row.containsMouse ? Qt.alpha(Kirigami.Theme.textColor, 0.12)
             : "transparent"
    }

    RowLayout {
        id: content
        anchors.fill: parent
        anchors.margins: Kirigami.Units.smallSpacing
        anchors.leftMargin: Kirigami.Units.smallSpacing * 2
        spacing: Kirigami.Units.smallSpacing * 2

        Kirigami.Icon {
            Layout.preferredWidth: Kirigami.Units.iconSizes.smallMedium
            Layout.preferredHeight: Kirigami.Units.iconSizes.smallMedium
            Layout.alignment: Qt.AlignVCenter
            source: row.iconName
        }
        ColumnLayout {
            Layout.fillWidth: true
            spacing: 0
            PC3.Label {
                Layout.fillWidth: true
                text: row.title
                elide: Text.ElideRight
            }
            PC3.Label {
                Layout.fillWidth: true
                text: row.detail
                font: Kirigami.Theme.smallFont
                opacity: 0.62
                elide: Text.ElideRight
            }
        }
    }
}
