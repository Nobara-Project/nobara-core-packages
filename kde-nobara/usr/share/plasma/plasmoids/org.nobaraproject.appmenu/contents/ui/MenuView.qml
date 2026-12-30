/*
    SPDX-FileCopyrightText: 2026 Nobara Project
    SPDX-License-Identifier: GPL-2.0-or-later
*/
pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Layouts
import QtQuick.Controls as QQC2
import org.kde.plasma.plasmoid
import org.kde.plasma.components as PC3
import org.kde.kirigami as Kirigami

FocusScope {
    id: root

    required property PlasmoidItem menu

    // Tessel's sizes (logical px at the default text size).
    readonly property int tileWidth: menu.px(136)
    readonly property int tileSpacing: menu.px(8)
    readonly property int iconSize: menu.px(48)
    readonly property int columns: 3
    readonly property int sideWidth: menu.px(Plasmoid.configuration.showSessionActions ? 260 : 180)
    readonly property int sideGap: menu.px(25)
    readonly property int bodyHeight: menu.px(600)
    readonly property int gridWidth: columns * (tileWidth + tileSpacing)

    // -1 = Favorites, otherwise a row of the root model (0 = All Applications).
    property int category: -1
    // Bumped when the root model rebuilds: modelForRow() is not a binding.
    property int revision: 0
    // Bumped when a favorite is added or removed, for AppTile's star.
    property int favoritesRevision: 0
    readonly property bool searching: search.text.length > 0

    readonly property var currentModel: {
        revision; // dependency
        if (searching) {
            return menu.runnerModel.count > 0 ? menu.runnerModel.modelForRow(0) : null
        }
        return category < 0 ? menu.rootModel.favoritesModel : menu.rootModel.modelForRow(category)
    }
    readonly property int currentCount: currentModel ? currentModel.count : 0

    readonly property string sectionTitle: {
        revision;
        if (searching) {
            return i18n("Search Results")
        }
        if (category < 0) {
            return i18n("Favorites")
        }
        return menu.rootModel.labelForRow(category)
    }

    implicitWidth: sideWidth + sideGap + gridWidth + Kirigami.Units.largeSpacing * 2
    implicitHeight: bodyHeight + menu.px(110)
    Keys.onEscapePressed: menu.closeMenu()

    function launch(model: var, row: int): void {
        if (model && row >= 0 && row < model.count) {
            model.trigger(row, "", null)
            menu.closeMenu()
        }
    }

    function reset(): void {
        search.text = ""
        category = -1
        grid.currentIndex = -1
        search.forceActiveFocus()
    }

    Connections {
        target: root.menu.rootModel
        function onRefreshed() {
            root.revision++
        }
    }

    Connections {
        target: root.menu
        function onMenuOpenChanged() {
            if (root.menu.menuOpen) {
                root.reset()
            }
        }
    }

    Component.onCompleted: reset()

    ColumnLayout {
        anchors.fill: parent
        spacing: root.menu.px(14)

        // Header: title, app count, settings.
        RowLayout {
            Layout.fillWidth: true
            spacing: root.menu.px(12)

            Kirigami.Heading {
                Layout.fillWidth: true
                level: 3
                text: i18n("Applications")
                elide: Text.ElideRight
            }
            PC3.Label {
                text: i18np("%1 app", "%1 apps", root.currentCount)
                opacity: 0.62
            }
            PC3.ToolButton {
                icon.name: "emblem-system-symbolic"
                display: QQC2.AbstractButton.IconOnly
                text: i18n("System Settings")
                PC3.ToolTip.text: text
                PC3.ToolTip.visible: hovered
                onClicked: root.menu.openSystemSettings()
            }
        }

        Kirigami.Separator {
            Layout.fillWidth: true
            opacity: 0.5
        }

        // The search field sits on the side nearer the panel.
        LayoutItemProxy {
            target: search
            visible: !root.menu.panelAtBottom
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: Math.round(root.sideGap / 2)

            // Left: Favorites, All Applications, categories; session actions.
            ColumnLayout {
                Layout.preferredWidth: root.sideWidth
                Layout.maximumWidth: root.sideWidth
                Layout.fillHeight: true
                spacing: Kirigami.Units.smallSpacing

                QQC2.ScrollView {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    QQC2.ScrollBar.horizontal.policy: QQC2.ScrollBar.AlwaysOff

                    ListView {
                        id: categories
                        clip: true
                        model: root.menu.rootModel
                        boundsBehavior: Flickable.StopAtBounds

                        header: CategoryRow {
                            width: categories.width
                            text: i18n("Favorites")
                            iconName: "bookmarks"
                            selected: root.category === -1 && !root.searching
                            onClicked: {
                                search.text = ""
                                root.category = -1
                            }
                        }

                        delegate: CategoryRow {
                            required property int index
                            required property var model
                            width: categories.width
                            // Top-level apps outside any category have no children.
                            visible: model.hasChildren === true && model.isSeparator !== true
                            height: visible ? implicitHeight : 0
                            text: model.display ?? ""
                            iconName: model.decoration
                            selected: root.category === index && !root.searching
                            onClicked: {
                                search.text = ""
                                root.category = index
                            }
                        }
                    }
                }

                Kirigami.Separator {
                    Layout.fillWidth: true
                    visible: sessionColumn.visible
                    opacity: 0.5
                }

                ColumnLayout {
                    id: sessionColumn
                    Layout.fillWidth: true
                    visible: Plasmoid.configuration.showSessionActions
                    spacing: 2

                    Repeater {
                        model: root.menu.sessionActions.filter(action => action.available)
                        delegate: SessionRow {
                            required property var modelData
                            Layout.fillWidth: true
                            title: modelData.title
                            detail: modelData.detail
                            iconName: modelData.icon
                            onClicked: root.menu.sessionAction(modelData.id)
                        }
                    }
                }
            }

            Kirigami.Separator {
                Layout.fillHeight: true
                opacity: 0.5
            }

            // Right: section title, Frequent row, app grid.
            ColumnLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                spacing: root.menu.px(10)

                PC3.Label {
                    text: root.sectionTitle
                    font.weight: Font.DemiBold
                    opacity: 0.85
                }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Kirigami.Units.smallSpacing
                    visible: root.category === 0 && !root.searching && root.menu.frequentModel.count > 0

                    PC3.Label {
                        text: i18n("Frequent")
                        font.weight: Font.DemiBold
                        opacity: 0.62
                    }
                    Row {
                        spacing: root.tileSpacing
                        Repeater {
                            model: root.menu.frequentModel
                            delegate: AppTile {
                                required property int index
                                required property var model
                                visible: index < root.columns
                                width: visible ? root.tileWidth : 0
                                menuView: root
                                sourceModel: root.menu.frequentModel
                                row: index
                                text: model.display ?? ""
                                iconSource: model.decoration
                                favoriteId: model.favoriteId || ""
                            }
                        }
                    }
                    Kirigami.Separator {
                        Layout.fillWidth: true
                        Layout.topMargin: Kirigami.Units.smallSpacing
                        opacity: 0.3
                    }
                }

                QQC2.ScrollView {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    QQC2.ScrollBar.horizontal.policy: QQC2.ScrollBar.AlwaysOff

                    GridView {
                        id: grid
                        clip: true
                        model: root.currentModel
                        cellWidth: root.tileWidth + root.tileSpacing
                        cellHeight: root.menu.px(112)
                        boundsBehavior: Flickable.StopAtBounds
                        keyNavigationEnabled: true
                        keyNavigationWraps: false
                        currentIndex: -1
                        highlightFollowsCurrentItem: false

                        delegate: AppTile {
                            required property int index
                            required property var model
                            width: root.tileWidth
                            height: grid.cellHeight - root.tileSpacing
                            menuView: root
                            sourceModel: root.currentModel
                            row: index
                            text: model.display ?? ""
                            iconSource: model.decoration
                            favoriteId: model.favoriteId || ""
                            current: GridView.isCurrentItem && grid.activeFocus
                        }

                        Keys.onReturnPressed: root.launch(root.currentModel, currentIndex)
                        Keys.onEnterPressed: root.launch(root.currentModel, currentIndex)
                        Keys.onUpPressed: event => {
                            if (currentIndex < root.columns) {
                                search.forceActiveFocus()
                            } else {
                                moveCurrentIndexUp()
                            }
                        }
                    }

                    Kirigami.PlaceholderMessage {
                        anchors.centerIn: parent
                        width: parent.width - Kirigami.Units.gridUnit * 2
                        visible: root.searching && root.currentCount === 0
                        icon.name: "system-search-symbolic"
                        text: i18n("No applications found")
                        explanation: i18n("Try a different search.")
                    }

                    Kirigami.PlaceholderMessage {
                        anchors.centerIn: parent
                        width: parent.width - Kirigami.Units.gridUnit * 2
                        visible: !root.searching && root.category === -1 && root.currentCount === 0
                        icon.name: "bookmarks"
                        text: i18n("No favorites yet")
                        explanation: i18n("Pin an application with its star to add it here.")
                    }
                }
            }
        }

        LayoutItemProxy {
            target: search
            visible: root.menu.panelAtBottom
        }
    }

    Kirigami.SearchField {
        id: search
        Layout.fillWidth: true
        placeholderText: i18n("Search all applications")
        onTextChanged: root.menu.runnerModel.query = text
        Keys.onDownPressed: {
            grid.forceActiveFocus()
            grid.currentIndex = 0
        }
        Keys.onReturnPressed: root.launch(root.currentModel, 0)
        Keys.onEnterPressed: root.launch(root.currentModel, 0)
    }
}
