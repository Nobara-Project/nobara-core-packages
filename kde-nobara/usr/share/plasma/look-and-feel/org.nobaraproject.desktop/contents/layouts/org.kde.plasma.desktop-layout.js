// One Nobara panel along the bottom of each screen. The panel template stays
// a single panel, so Add Panel > Nobara still adds just one.
for (var i = 0; i < screenCount; ++i) {
    // A copy: panelIds itself re-reads the current panels on every access.
    var before = panelIds.map(function (id) { return id })
    loadTemplate("org.kde.plasma.desktop.nobaraPanel")
    var added = panelIds.filter(function (id) { return before.indexOf(id) < 0 })
    if (added.length === 0) {
        continue
    }
    var panel = panelById(added[0])
    panel.screen = i
    // A new panel takes a free edge of the screen it was made on, which for
    // the second and later panels is not the bottom one.
    panel.location = "bottom"
}
