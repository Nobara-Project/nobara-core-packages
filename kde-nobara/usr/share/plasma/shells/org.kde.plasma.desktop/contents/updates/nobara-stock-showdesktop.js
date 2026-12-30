// kde-nobara no longer ships its own "Peek at Desktop" widget
// (org.kde.plasma.nobara.showdesktop). Plasma runs this script once per user:
// it puts KDE's stock widget in the same place in each panel, then removes
// the old one, which would otherwise show as "widget not found".
var OLD = "org.kde.plasma.nobara.showdesktop";
var NEW = "org.kde.plasma.showdesktop";

panels().forEach(function (panel) {
    panel.widgets(OLD).forEach(function (old) {
        var index = old.index;
        var widget = panel.addWidget(NEW);
        if (index >= 0) {
            widget.index = index;
        }
        old.remove();
    });
});

desktops().forEach(function (desktop) {
    desktop.widgets(OLD).forEach(function (old) {
        var g = old.geometry;
        desktop.addWidget(NEW, g.x, g.y, g.width, g.height);
        old.remove();
    });
});
