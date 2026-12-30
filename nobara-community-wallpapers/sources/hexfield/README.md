# Hexfield

Source for the `Nobara-Hexfield` wallpaper (the Nobara KDE default).
It is not installed; the rendered images are in
`usr/share/wallpapers/Nobara-Hexfield/contents/images/`.

Render with Blender 5.x (Cycles). Output paths must be absolute:

    blender -b --factory-startup -P hexfield.py -- --size 3840x2160 --samples 512 --render /abs/hexfield-3840x2160.png
    blender -b --factory-startup -P hexfield.py -- --size 7680x2160 --samples 384 --render /abs/hexfield-7680x2160.png

The packaged sizes come from those two renders:

- 3840x2160 (16:9): the 4K render
- 3456x2160 (16:10): centre crop of the 4K render
- 5040x2160 (21:9): centre crop of the 32:9 render
- 7680x2160 (32:9): the wide render

Saved as WebP quality 92. On AMD GPUs the script turns off HIP RT, which
renders the field as broken slivers.
