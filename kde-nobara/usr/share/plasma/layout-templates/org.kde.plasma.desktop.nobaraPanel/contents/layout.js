var panel = new Panel

// No need to set panel.location as ShellCorona::addPanel will automatically pick one available edge

// 48 px, the Windows 11 taskbar height, whatever the font size. Plasma
// keeps task icons at 28 px from 40 to 48 px, so this sets the space
// around them: about 10 px above and below.
panel.height = 48

// A standard panel across the whole screen edge, like Tessel's bar: not
// floating, and not capped in width on wide screens.
panel.floating = false
panel.lengthMode = "fill"

// Laid out like Tessel's bar:
//   left:   power/session button, workspace indicator
//   centre: Nobara app menu (laid out like Tessel's), the task manager
//           (pinned App Center, browser, Settings and Dolphin, then grouped
//           running apps), then the trash
//   right:  system tray, clock, peek at desktop
// The two flexible spacers keep the centre group centred on the panel.

function addSpacer() {
    var spacer = panel.addWidget("org.kde.plasma.panelspacer")
    spacer.currentConfigGroup = ["General"]
    spacer.writeConfig("expanding", true)
    return spacer
}

// Left. One button that opens the logout screen (sleep, restart, shut down,
// log out), like Tessel's session button, with a monochrome power icon.
panel.addWidget("org.nobaraproject.session")
// Workspaces as dots, the current one a wider pill, like Tessel's bar.
panel.addWidget("org.nobaraproject.workspaces")

addSpacer()

// Centre.
panel.addWidget("org.nobaraproject.appmenu")
// Pinned apps are task manager launchers, so an open app's window takes the
// place of its pin instead of adding a second icon.
var tasks = panel.addWidget("org.kde.plasma.icontasks")
tasks.currentConfigGroup = ["General"]
tasks.writeConfig("launchers", [
    "applications:org.dnf.AppCenter.desktop",
    "preferred://browser",
    "applications:systemsettings.desktop",
    "applications:org.kde.dolphin.desktop",
])
// The trash widget is a drop target that shows whether the trash is empty;
// opening it opens Dolphin, which joins Dolphin's pin.
panel.addWidget("org.kde.plasma.trash")

addSpacer()

// Right.
// Invisible helper that applies the Nobara folder colours on first login.
panel.addWidget("com.kde.plasma.nobara.runcommand")

/* Next up is determining whether to add the Input Method Panel
 * widget to the panel or not. This is done based on whether
 * the system locale's language id is a member of the following
 * white list of languages which are known to pull in one of
 * our supported IME backends when chosen during installation
 * of common distributions. */

var langIds = ["as",    // Assamese
"bn",    // Bengali
"bo",    // Tibetan
"brx",   // Bodo
"doi",   // Dogri
"gu",    // Gujarati
"hi",    // Hindi
"ja",    // Japanese
"kn",    // Kannada
"ko",    // Korean
"kok",   // Konkani
"ks",    // Kashmiri
"lep",   // Lepcha
"mai",   // Maithili
"ml",    // Malayalam
"mni",   // Manipuri
"mr",    // Marathi
"ne",    // Nepali
"or",    // Odia
"pa",    // Punjabi
"sa",    // Sanskrit
"sat",   // Santali
"sd",    // Sindhi
"si",    // Sinhala
"ta",    // Tamil
"te",    // Telugu
"th",    // Thai
"ur",    // Urdu
"vi",    // Vietnamese
"zh_CN", // Simplified Chinese
"zh_TW"] // Traditional Chinese

if (langIds.indexOf(languageId) != -1) {
    panel.addWidget("org.kde.plasma.kimpanel");
}

panel.addWidget("org.kde.plasma.systemtray")
panel.addWidget("org.kde.plasma.digitalclock")
// Peek at Desktop with a light outline icon (the theme's own, so the icon
// theme cannot swap in a full-colour one) instead of the solid block.
var peek = panel.addWidget("org.kde.plasma.showdesktop")
peek.currentConfigGroup = ["General"]
peek.writeConfig("icon", "nobara-show-desktop-symbolic")
