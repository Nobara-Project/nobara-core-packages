/*
    SPDX-FileCopyrightText: 2026 Nobara Project
    SPDX-License-Identifier: GPL-2.0-or-later
*/
import QtQuick
import QtQuick.Layouts
import QtQuick.Controls as QQC2
import org.kde.plasma.components as PC3
import org.kde.kirigami as Kirigami

// An application tile: large icon, name under it, and a star to pin it to
// Favorites (shown on hover, and always while pinned).
MouseArea {
    id: tile

    required property Item menuView
    property var sourceModel
    property int row: -1
    property alias text: label.text
    property var iconSource
    property string favoriteId
    property bool current: false

    readonly property var favorites: menuView.menu.rootModel.favoritesModel
    // isFavorite() is not a binding; re-read it whenever favorites change.
    readonly property bool pinned: favoriteId !== "" && favorites.count >= 0 && menuView.favoritesRevision >= 0
        && favorites.isFavorite(favoriteId)

    implicitWidth: menuView.tileWidth
    implicitHeight: menuView.menu.px(104)
    hoverEnabled: true
    acceptedButtons: Qt.LeftButton
    cursorShape: Qt.PointingHandCursor
    Accessible.role: Accessible.Button
    Accessible.name: text

    onClicked: menuView.launch(sourceModel, row)

    Rectangle {
        anchors.fill: parent
        radius: Kirigami.Units.cornerRadius
        color: tile.pressed ? Qt.alpha(Kirigami.Theme.highlightColor, 0.24)
             : tile.current ? Qt.alpha(Kirigami.Theme.highlightColor, 0.22)
             : tile.containsMouse ? Qt.alpha(Kirigami.Theme.textColor, 0.09)
             : "transparent"
        border.width: tile.current ? 1 : 0
        border.color: Qt.alpha(Kirigami.Theme.highlightColor, 0.45)
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: Kirigami.Units.smallSpacing * 2
        spacing: Kirigami.Units.smallSpacing

        Kirigami.Icon {
            Layout.alignment: Qt.AlignHCenter
            Layout.preferredWidth: tile.menuView.iconSize
            Layout.preferredHeight: tile.menuView.iconSize
            source: tile.iconSource
        }
        PC3.Label {
            id: label
            Layout.fillWidth: true
            Layout.fillHeight: true
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignTop
            wrapMode: Text.Wrap
            maximumLineCount: 2
            elide: Text.ElideRight
        }
    }

    PC3.ToolButton {
        anchors.top: parent.top
        anchors.right: parent.right
        visible: tile.favoriteId !== "" && (tile.pinned || tile.containsMouse || hovered)
        icon.name: tile.pinned ? "starred-symbolic" : "non-starred-symbolic"
        display: QQC2.AbstractButton.IconOnly
        text: tile.pinned ? i18n("Remove from Favorites") : i18n("Add to Favorites")
        PC3.ToolTip.text: text
        PC3.ToolTip.visible: hovered
        onClicked: {
            if (tile.pinned) {
                tile.favorites.removeFavorite(tile.favoriteId)
            } else {
                tile.favorites.addFavorite(tile.favoriteId, -1)
            }
            tile.menuView.favoritesRevision++
        }
    }
}
