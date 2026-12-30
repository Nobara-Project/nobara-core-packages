#!/bin/bash
# Forget that the Nobara theme was applied once another global theme is in
# use, so nobara-apply-theme.sh runs again if Nobara is chosen later.
if ! grep -qs 'name=Nobara' "$HOME/.config/kdedefaults/plasmarc"; then
    rm -f "$HOME/.config/nobara-theme-first-apply" "$HOME/.config/nobara-theme-wallpaper-accent"
    sed -i '/nobara-libadwaita\.css/d' "$HOME/.config/gtk-4.0/gtk.css" 2>/dev/null
fi
