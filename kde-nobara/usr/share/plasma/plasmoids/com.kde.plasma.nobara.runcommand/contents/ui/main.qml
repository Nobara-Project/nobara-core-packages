/*
 *    SPDX-FileCopyrightText: 2012 Gregor Taetzner <gregor@freenet.de>
 *    SPDX-FileCopyrightText: 2020 Ivan Čukić <ivan.cukic at kde.org>
 *
 *    SPDX-License-Identifier: LGPL-2.0-or-later
 */

// Invisible panel helper: runs nobara-apply-theme.sh once when the panel loads.
import QtQuick
import org.kde.plasma.plasmoid
import org.kde.plasma.plasma5support as Plasma5Support

PlasmoidItem {
    id: root
    visible: false

    Plasma5Support.DataSource {
        id: executable
        engine: "executable"
        connectedSources: []
        onNewData: (source, data) => disconnectSource(source)
    }

    Component.onCompleted: {
        executable.connectSource("/usr/share/plasma/look-and-feel/org.nobaraproject.desktop/nobara-apply-theme.sh")
    }
}
