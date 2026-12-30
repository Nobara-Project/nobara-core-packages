"""Build and render the "Hexfield" wallpaper for Nobara KDE.

A field of dark graphite hexagonal columns rising in a slow swell, lit from
below: light from under the field comes up through the seams between the
columns, tanzanite on the left shading into blue zircon on the right, the
colors of the Nobara logo and of Tessel's "Slate" wallpaper. The Nobara mark
floats over the center in graphite, with a neon edge and a glowing eye. The
camera looks down steeply, so the field fills the whole frame with no horizon.
The mark is read from nobara-mark.svg beside this script.

    blender -b --factory-startup -P hexfield.py -- [options]

    --save FILE.blend     save the scene as a project file
    --render FILE.png     render a still
    --size WxH            output size (default 3840x2160)
    --samples N           Cycles samples (default 1024)
    --cpu                 render on the CPU instead of the GPU
    --preview             coarse settings for a quick look

The camera keeps its vertical field of view, so a wider size shows more of
the field at the sides and every aspect ratio shares the same center.
"""
import argparse
import math
import random
import sys

import os

import bmesh
import bpy
from mathutils import Vector

# ---- palette (sRGB hex), from Tessel's "Slate" ---------------------------------
GRAPHITE = "#131417"        # the columns
GRAPHITE_HIGH = "#1d1e24"   # the columns' bevelled edges catch a little more
HAZE = "#090a10"            # the far fade (unused while FADE is None)
SEAM = ("#5446c2", "#2b3496", "#2c8cc2")   # tanzanite -> deep tanzanite -> blue zircon, left to right
SEAM_POWER = 28.0
KEY_COLOR, KEY_POWER = "#b9c2ff", 900.0     # a cool soft light from above and behind
RIM_COLOR, RIM_POWER = "#2c8cc2", 1400.0    # zircon from behind, along the tops
ROUGHNESS = 0.32
COAT = 0.6

# ---- the field --------------------------------------------------------------------
RADIUS = 1.0                # center to corner of a column
GAP = 0.16                  # width of a seam
COLUMNS, ROWS = 340, 170
FLOOR = -0.6                # where the light under the field sits
SEED = 7
LIT_SHARE = 0.022            # share of columns whose top glows
LIT_POWER = 2.6
MIST = 0.30                 # how much of the seam colors the far mist carries

# ---- the mark ---------------------------------------------------------------------
# The Nobara mark (the "n" with the penguin and its eye), standing over the
# swell in the middle of the picture: a graphite face like the columns, with
# glowing tanzanite sides and a blue zircon eye.
MARK_SVG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nobara-mark.svg")
MARK_HEIGHT = 2.6
MARK_BORDER = 0.06          # width of the glowing border on the face
MARK_DEPTH = 0.32
MARK_AT = 0.6               # how far along the line from the camera to TARGET the mark stands
MARK_EDGE = ("#6876f2", 3.2)   # the logo's tanzanite, glowing
MARK_EYE = ("#5cc6f2", 4.0)    # the logo's blue zircon, glowing

HORIZON = 0.78              # height of the horizon on the screen, from the bottom
SKY_DARKEN = 0.85           # how much darker the top of the sky is than the horizon

CAMERA = Vector((0.0, -12.0, 14.0))
TARGET = Vector((1.5, 10.0, 0.0))
LENS = 38
F_STOP = 3.5                # soft in front and far behind, sharp around the crest
FADE = None                 # (start, end) distances to melt the field into a haze; None: no haze


def srgb(hex_color, alpha=1.0):
    """sRGB hex -> scene-linear RGBA."""
    value = hex_color.lstrip("#")
    channels = [int(value[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return (*linear, alpha)


def height(x, y, rng):
    """The swell: a broad rise toward the center right, slow waves across it
    and a little unevenness so the tops catch the light one by one."""
    crest = 3.6 * math.exp(-((x - 5.0) ** 2) / 160.0 - ((y - 9.0) ** 2) / 90.0)
    waves = 0.45 * math.sin(0.33 * x + 0.21 * y + 0.8) + 0.25 * math.sin(0.17 * x - 0.41 * y)
    return 0.35 + crest + waves + rng.uniform(-0.12, 0.12)


def build_field(collection, material, lit_material):
    rng = random.Random(SEED)
    mesh = bpy.data.meshes.new("Field")
    bm = bmesh.new()
    inner = RADIUS - GAP / 2
    dx = math.sqrt(3) * RADIUS
    dy = 1.5 * RADIUS
    for row in range(ROWS):
        for col in range(COLUMNS):
            x = (col - COLUMNS / 2) * dx + (dx / 2 if row % 2 else 0.0)
            y = -8.0 + row * dy
            top = height(x, y, rng)
            ring_bottom, ring_top = [], []
            for k in range(6):
                angle = math.radians(60 * k + 30)
                px, py = x + inner * math.cos(angle), y + inner * math.sin(angle)
                ring_bottom.append(bm.verts.new((px, py, FLOOR - 0.2)))
                ring_top.append(bm.verts.new((px, py, top)))
            top_face = bm.faces.new(ring_top)
            if y > 6.0 and rng.random() < LIT_SHARE * (0.4 + 1.2 * math.exp(-((x - 5.0) ** 2) / 200.0)):
                top_face.material_index = 1
            for k in range(6):
                n = (k + 1) % 6
                bm.faces.new((ring_bottom[k], ring_bottom[n], ring_top[n], ring_top[k]))
    bm.normal_update()
    bm.to_mesh(mesh)
    bm.free()
    for polygon in mesh.polygons:
        polygon.use_smooth = False
    obj = bpy.data.objects.new("Field", mesh)
    obj.data.materials.append(material)
    obj.data.materials.append(lit_material)
    bevel = obj.modifiers.new("Edges", "BEVEL")
    bevel.width = 0.035
    bevel.segments = 3
    bevel.limit_method = "ANGLE"
    bevel.use_clamp_overlap = True
    collection.objects.link(obj)
    return obj


def mist_color(tree, x_socket, x_min, x_max):
    """The far mist: the haze, tinted tanzanite on the left and blue zircon on
    the right."""
    nodes, links = tree.nodes, tree.links
    across = nodes.new("ShaderNodeMapRange")
    across.inputs["From Min"].default_value = x_min
    across.inputs["From Max"].default_value = x_max
    links.new(x_socket, across.inputs["Value"])
    hue = nodes.new("ShaderNodeMix")
    hue.data_type = "RGBA"
    links.new(across.outputs["Result"], hue.inputs["Factor"])
    hue.inputs["A"].default_value = srgb(SEAM[0])
    hue.inputs["B"].default_value = srgb(SEAM[2])
    tint = nodes.new("ShaderNodeMix")
    tint.data_type = "RGBA"
    tint.inputs["Factor"].default_value = MIST
    tint.inputs["A"].default_value = srgb(HAZE)
    links.new(hue.outputs["Result"], tint.inputs["B"])
    return tint.outputs["Result"]


def depth_fade(tree, shader_socket, start=None, end=None):
    """Mix a surface into the haze with its distance into the scene."""
    if start is None:
        return shader_socket
    nodes, links = tree.nodes, tree.links
    geometry = nodes.new("ShaderNodeNewGeometry")
    split = nodes.new("ShaderNodeSeparateXYZ")
    links.new(geometry.outputs["Position"], split.inputs["Vector"])
    ramp = nodes.new("ShaderNodeMapRange")
    ramp.inputs["From Min"].default_value = start
    ramp.inputs["From Max"].default_value = end
    ramp.interpolation_type = "SMOOTHERSTEP"
    links.new(split.outputs["Y"], ramp.inputs["Value"])
    fog = nodes.new("ShaderNodeEmission")
    screen = nodes.new("ShaderNodeSeparateXYZ")
    links.new(nodes.new("ShaderNodeTexCoord").outputs["Window"], screen.inputs["Vector"])
    links.new(mist_color(tree, screen.outputs["X"], 0.0, 1.0), fog.inputs["Color"])
    mix = nodes.new("ShaderNodeMixShader")
    links.new(ramp.outputs["Result"], mix.inputs["Fac"])
    links.new(shader_socket, mix.inputs[1])
    links.new(fog.outputs["Emission"], mix.inputs[2])
    return mix.outputs["Shader"]


def graphite_material():
    material = bpy.data.materials.new("Graphite")
    material.use_nodes = True
    tree = material.node_tree
    bsdf = tree.nodes["Principled BSDF"]
    bsdf.inputs["Base Color"].default_value = srgb(GRAPHITE)
    bsdf.inputs["Metallic"].default_value = 0.35
    bsdf.inputs["Roughness"].default_value = ROUGHNESS
    bsdf.inputs["Coat Weight"].default_value = COAT
    bsdf.inputs["Coat Roughness"].default_value = 0.12
    tree.links.new(depth_fade(tree, bsdf.outputs["BSDF"], *(FADE or ())), tree.nodes["Material Output"].inputs["Surface"])
    return material


def seam_material(name, power):
    """The light under the field: a gradient across x, from tanzanite to blue
    zircon, fading into the haze far back."""
    material = bpy.data.materials.new(name)
    material.use_nodes = True
    tree = material.node_tree
    nodes, links = tree.nodes, tree.links
    nodes.remove(nodes["Principled BSDF"])
    geometry = nodes.new("ShaderNodeNewGeometry")
    split = nodes.new("ShaderNodeSeparateXYZ")
    links.new(geometry.outputs["Position"], split.inputs["Vector"])
    across = nodes.new("ShaderNodeMapRange")
    across.inputs["From Min"].default_value = -24.0
    across.inputs["From Max"].default_value = 26.0
    links.new(split.outputs["X"], across.inputs["Value"])
    ramp = nodes.new("ShaderNodeValToRGB")
    elements = ramp.color_ramp.elements
    elements[0].position, elements[0].color = 0.0, srgb(SEAM[0])
    elements[1].position, elements[1].color = 1.0, srgb(SEAM[2])
    middle = elements.new(0.48)
    middle.color = srgb(SEAM[1])
    ramp.color_ramp.interpolation = "EASE"
    links.new(across.outputs["Result"], ramp.inputs["Fac"])
    emission = nodes.new("ShaderNodeEmission")
    emission.inputs["Strength"].default_value = power
    links.new(ramp.outputs["Color"], emission.inputs["Color"])
    links.new(depth_fade(tree, emission.outputs["Emission"], *(FADE or ())), nodes["Material Output"].inputs["Surface"])
    return material


def build_floor(collection, material):
    mesh = bpy.data.meshes.new("Seam light")
    half_x = COLUMNS * math.sqrt(3) * RADIUS / 2 + 4
    y0, y1 = -10.0, -8.0 + ROWS * 1.5 * RADIUS + 2
    mesh.from_pydata([(-half_x, y0, FLOOR), (half_x, y0, FLOOR), (half_x, y1, FLOOR), (-half_x, y1, FLOOR)], [], [(0, 1, 2, 3)])
    obj = bpy.data.objects.new("Seam light", mesh)
    obj.data.materials.append(material)
    collection.objects.link(obj)


def mark_position():
    return CAMERA.lerp(TARGET, MARK_AT)


def glow_material(name, color, power):
    material = bpy.data.materials.new(name)
    material.use_nodes = True
    tree = material.node_tree
    nodes = tree.nodes
    nodes.remove(nodes["Principled BSDF"])
    emission = nodes.new("ShaderNodeEmission")
    emission.inputs["Color"].default_value = srgb(color)
    emission.inputs["Strength"].default_value = power
    tree.links.new(emission.outputs["Emission"], nodes["Material Output"].inputs["Surface"])
    return material


def clean_mesh(mesh, distance=0.002):
    """Merge the near-duplicate points the logo's path leaves along its short
    steps and drop the sliver triangles between them: Solidify pushes their
    points out through the glowing outline otherwise."""
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bmesh.ops.remove_doubles(bm, verts=bm.verts[:], dist=distance)
    bmesh.ops.dissolve_degenerate(bm, edges=bm.edges[:], dist=distance)
    bmesh.ops.triangulate(bm, faces=[f for f in bm.faces if len(f.verts) > 3])
    for face in bm.faces:
        if face.normal.z < 0:
            face.normal_flip()
    bm.to_mesh(mesh)
    bm.free()
    return mesh


def resample_loop(loop, spacing):
    """Points every `spacing` along a closed loop, plus every sharp corner."""
    closed = loop + [loop[0]]
    out = []
    carry = 0.0
    for i in range(len(closed) - 1):
        a, b = closed[i], closed[i + 1]
        length = (b - a).length
        if length == 0.0:
            continue
        before = closed[i - 1] if i else loop[-1]
        turn = (a - before).normalized().angle((b - a).normalized(), 0.0) if (a - before).length else 0.0
        if turn > math.radians(35) and (not out or (out[-1] - a).length > spacing * 0.25):
            out.append(a.copy())
            carry = 0.0
        t = spacing - carry
        while t < length:
            out.append(a.lerp(b, t / length))
            t += spacing
        carry = length - (t - spacing)
    return out


def smooth_loop(points, rounds=4):
    """Ease the gentle corners of a closed loop; sharp ones (the beak, the tip
    of the leg) stay sharp."""
    for _ in range(rounds):
        smoothed = []
        n = len(points)
        for i, co in enumerate(points):
            before, after = points[i - 1], points[(i + 1) % n]
            if (co - before).length and (after - co).length:
                turn = (co - before).normalized().angle((after - co).normalized(), 0.0)
            else:
                turn = 0.0
            smoothed.append(co if turn > math.radians(35) else (before + co * 2 + after) / 4)
        points = smoothed
    return points


def outline_tube(path, name):
    """A tube of MARK_BORDER width along each closed loop of a flat edge mesh.
    Points closer together than the tube is wide are dropped first: the logo's
    path has a few very short steps (one at the foot of the right leg) where a
    tube would fold over itself."""
    neighbors = {}
    for edge in path.edges:
        a, b = edge.vertices
        neighbors.setdefault(a, []).append(b)
        neighbors.setdefault(b, []).append(a)
    seen, loops = set(), []
    for start in neighbors:
        if start in seen:
            continue
        loop, previous, current = [], None, start
        while current not in seen:
            seen.add(current)
            loop.append(path.vertices[current].co.copy())
            following = [n for n in neighbors[current] if n != previous and n not in seen]
            if not following:
                break
            previous, current = current, following[0]
        loops.append(loop)
    bpy.data.meshes.remove(path)
    curve = bpy.data.curves.new(name, "CURVE")
    curve.dimensions = "3D"
    curve.twist_mode = "Z_UP"
    curve.bevel_depth = MARK_BORDER / 2
    curve.bevel_resolution = 4
    for loop in loops:
        points = smooth_loop(resample_loop(loop, MARK_BORDER * 0.4))
        spline = curve.splines.new("POLY")
        spline.points.add(len(points) - 1)
        for point, co in zip(spline.points, points):
            # On the face, not through it, so no sliver of the face can cover it.
            point.co = (co.x, co.y, MARK_BORDER / 2, 1.0)
        spline.use_cyclic_u = True
    holder = bpy.data.objects.new(name, curve)
    bpy.context.scene.collection.objects.link(holder)
    mesh = bpy.data.meshes.new_from_object(holder.evaluated_get(bpy.context.evaluated_depsgraph_get()))
    mesh.name = name
    bpy.data.objects.remove(holder)
    bpy.data.curves.remove(curve)
    return mesh


def build_mark(collection, face_material):
    """Import the mark, make it a flat graphite shape of the given height with
    depth behind it, trace its outline with a thin glowing tube and stand it
    up facing the camera."""
    before = set(bpy.data.objects)
    bpy.ops.import_curve.svg(filepath=MARK_SVG)
    # The importer gives one curve per path, in file order: the body, then the eye.
    body, eye = [o for o in bpy.data.objects if o not in before]
    width, height_svg = body.dimensions.x, body.dimensions.y
    corner = body.matrix_world @ Vector(body.bound_box[0])
    center = corner + Vector((width / 2, height_svg / 2, 0.0))
    scale = MARK_HEIGHT / height_svg

    def to_mesh(curve, name):
        mesh = bpy.data.meshes.new_from_object(curve)
        mesh.name = name
        mesh.transform(curve.matrix_world)
        mesh.materials.clear()          # drop the importer's flat color
        for v in mesh.vertices:
            v.co = (v.co - center) * scale
        return mesh

    body.data.fill_mode = eye.data.fill_mode = "BOTH"
    body.data.resolution_u = eye.data.resolution_u = 48
    face = clean_mesh(to_mesh(body, "Mark"))
    eye_mesh = clean_mesh(to_mesh(eye, "Mark eye"))
    body.data.fill_mode = "NONE"
    outline = outline_tube(to_mesh(body, "Mark path"), "Mark outline")
    bpy.data.objects.remove(body)
    bpy.data.objects.remove(eye)

    position = mark_position()
    # Local +Z (the face) toward the camera, local +Y up.
    rotation = (CAMERA - position).to_track_quat("Z", "Y").to_euler()
    objects = []
    for mesh, material, depth in ((face, face_material, MARK_DEPTH),
                                  (eye_mesh, glow_material("Mark eye", *MARK_EYE), MARK_DEPTH * 0.5),
                                  (outline, glow_material("Mark edge", *MARK_EDGE), 0.0)):
        for polygon in mesh.polygons:
            polygon.use_smooth = depth == 0.0
        obj = bpy.data.objects.new(mesh.name, mesh)
        obj.data.materials.append(material)
        if depth:
            solid = obj.modifiers.new("Depth", "SOLIDIFY")
            solid.thickness = depth
            solid.offset = -1.0
        obj.location = position
        obj.rotation_euler = rotation
        collection.objects.link(obj)
        objects.append(obj)
    return objects


def build_world():
    world = bpy.data.worlds.new("Backdrop")
    world.use_nodes = True
    tree = world.node_tree
    nodes, links = tree.nodes, tree.links
    nodes.clear()
    # The sky, by position on the screen so every size gets the same
    # gradient: the mist's glow along the horizon, darkening upward.
    screen = nodes.new("ShaderNodeSeparateXYZ")
    links.new(nodes.new("ShaderNodeTexCoord").outputs["Window"], screen.inputs["Vector"])
    glow = mist_color(tree, screen.outputs["X"], 0.0, 1.0)
    up = nodes.new("ShaderNodeMapRange")
    up.inputs["From Min"].default_value = HORIZON
    up.inputs["From Max"].default_value = 1.0
    up.inputs["To Max"].default_value = SKY_DARKEN
    links.new(screen.outputs["Y"], up.inputs["Value"])
    sky = nodes.new("ShaderNodeMix")
    sky.data_type = "RGBA"
    links.new(up.outputs["Result"], sky.inputs["Factor"])
    links.new(glow, sky.inputs["A"])
    sky.inputs["B"].default_value = srgb(HAZE)
    color = sky.outputs["Result"]
    background = nodes.new("ShaderNodeBackground")
    links.new(color, background.inputs["Color"])
    background.inputs["Strength"].default_value = 1.0
    links.new(background.outputs["Background"], nodes.new("ShaderNodeOutputWorld").inputs["Surface"])
    return world


def area_light(collection, name, location, target, color, power, size):
    data = bpy.data.lights.new(name, "AREA")
    data.shape = "RECTANGLE"
    data.size, data.size_y = size
    data.energy = power
    data.color = srgb(color)[:3]
    obj = bpy.data.objects.new(name, data)
    obj.location = location
    obj.rotation_euler = (Vector(target) - Vector(location)).to_track_quat("-Z", "Y").to_euler()
    collection.objects.link(obj)
    return obj


def build_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.name = "Hexfield"
    collection = scene.collection
    scene.world = build_world()
    graphite = graphite_material()
    build_field(collection, graphite, seam_material("Lit top", LIT_POWER))
    build_mark(collection, graphite)
    build_floor(collection, seam_material("Seam light", SEAM_POWER))
    # A cool soft light from above and behind gives the tops a sheen; a
    # zircon strip far behind draws a line along the edges facing away.
    area_light(collection, "Key", (-14, 30, 22), (2, 6, 0), KEY_COLOR, KEY_POWER, (30, 14))
    area_light(collection, "Rim", (8, 48, 6), (2, 8, 1), RIM_COLOR, RIM_POWER, (60, 3))

    camera_data = bpy.data.cameras.new("Camera")
    camera_data.lens = LENS
    camera_data.sensor_fit = "VERTICAL"
    camera_data.sensor_height = 24
    camera_data.clip_end = 300
    if F_STOP:
        camera_data.dof.use_dof = True
        camera_data.dof.focus_distance = (mark_position() - CAMERA).length
        camera_data.dof.aperture_fstop = F_STOP
    camera = bpy.data.objects.new("Camera", camera_data)
    camera.location = CAMERA
    camera.rotation_euler = (TARGET - CAMERA).to_track_quat("-Z", "Y").to_euler()
    collection.objects.link(camera)
    scene.camera = camera
    # AgX when this Blender's color management loads; Standard otherwise
    # (some builds cannot read their own OpenColorIO config).
    try:
        scene.view_settings.view_transform = "AgX"
        scene.view_settings.look = "AgX - Medium High Contrast"
    except TypeError:
        scene.view_settings.view_transform = "Standard"
    return scene


def build_compositor(scene):
    """Bloom on the seams, as a lens would give it."""
    group = bpy.data.node_groups.new("Finish", "CompositorNodeTree")
    scene.compositing_node_group = group
    group.interface.new_socket("Image", in_out="OUTPUT", socket_type="NodeSocketColor")
    nodes, links = group.nodes, group.links
    layers = nodes.new("CompositorNodeRLayers")
    glare = nodes.new("CompositorNodeGlare")
    for kind in ("Bloom", "Fog Glow"):
        try:
            glare.inputs["Type"].default_value = kind
            break
        except TypeError:
            continue
    glare.inputs["Quality"].default_value = "High"
    glare.inputs["Threshold"].default_value = 0.45
    glare.inputs["Strength"].default_value = 0.55
    glare.inputs["Smoothness"].default_value = 0.5
    glare.inputs["Saturation"].default_value = 1.0
    glare.inputs["Size"].default_value = 0.7
    out = nodes.new("NodeGroupOutput")
    links.new(layers.outputs["Image"], glare.inputs["Image"])
    links.new(glare.outputs["Image"], out.inputs["Image"])


def configure_render(scene, width, height_px, samples, use_gpu, preview):
    render = scene.render
    render.engine = "CYCLES"
    render.resolution_x, render.resolution_y = width, height_px
    render.resolution_percentage = 100
    render.image_settings.file_format = "PNG"
    render.image_settings.color_mode = "RGB"
    render.image_settings.color_depth = "8"
    render.image_settings.compression = 60
    render.dither_intensity = 1.6
    cycles = scene.cycles
    cycles.samples = samples
    cycles.use_adaptive_sampling = True
    cycles.adaptive_threshold = 0.03 if preview else 0.005
    cycles.use_denoising = True
    cycles.max_bounces = 8
    cycles.glossy_bounces = 4
    cycles.diffuse_bounces = 3
    cycles.caustics_reflective = False
    cycles.caustics_refractive = False
    cycles.sample_clamp_indirect = 8.0
    if use_gpu:
        preferences = bpy.context.preferences.addons["cycles"].preferences
        try:
            preferences.compute_device_type = "HIP"
            # HIP RT (hardware ray tracing) draws this field as broken
            # slivers on an RX 9070 XT in Blender 5.2; plain HIP is correct.
            preferences.use_hiprt = False
            preferences.get_devices()
            for device in preferences.devices:
                device.use = device.type == "HIP" and "Radeon" in device.name
            if any(device.use for device in preferences.devices):
                cycles.device = "GPU"
                print("Rendering on", [d.name for d in preferences.devices if d.use])
        except Exception as error:
            print("GPU rendering unavailable:", error)


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    parser = argparse.ArgumentParser(prog="hexfield.py")
    parser.add_argument("--save")
    parser.add_argument("--render")
    parser.add_argument("--size", default="3840x2160")
    parser.add_argument("--samples", type=int, default=1024)
    parser.add_argument("--cpu", action="store_true")
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args(argv)
    width, height_px = (int(v) for v in args.size.lower().split("x"))
    scene = build_scene()
    build_compositor(scene)
    configure_render(scene, width, height_px, args.samples, not args.cpu, args.preview)
    if args.save:
        bpy.ops.wm.save_as_mainfile(filepath=args.save, compress=True)
    if args.render:
        scene.render.filepath = args.render
        bpy.ops.render.render(write_still=True)


if __name__ == "__main__":
    main()
