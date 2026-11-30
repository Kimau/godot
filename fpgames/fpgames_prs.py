# fpgames_prs.py
# * SOURCE OF TRUTH for the fpgames branch of kimau/godot: which fork-only
#   branches and upstream PRs go in, in what order, and which PRs are held
#   back. build_fpgames.py reads this, and flammable.md is generated from it.
# * Every entry is a branch on the fork and becomes one squashed commit on
#   top of master. Change the branch, push it, rebuild; never edit fpgames.
# * PR titles are the titles on GitHub; keep them in step when a PR is renamed.

UPSTREAM_REMOTE = "origin"  # godotengine/godot
FORK_REMOTE = "kimau"  # kimau/godot, where the branches live
BRANCH = "fpgames"
UPSTREAM_URL = "https://github.com/godotengine/godot/pull/"  # + PR number

# Fork-only changes, applied first. Not upstream pull requests.
FORK = [
    dict(branch="fpgames-tools", area="Fork tooling", title="fpgames: Add the tooling that builds this branch"),
    dict(branch="fastbuild-support", area="Build system", title="Add FASTBuild support for Windows engine builds"),
]

# Upstream PRs, applied in this order. None of these touch the same lines as another.
INCLUDE = [
    dict(
        pr=117370,
        branch="string_code",
        area="Core",
        title="Core: Optimize string formatting and allocation in `String::get_with_code_lines` to single allocation",
    ),
    dict(
        pr=125547,
        branch="vulkan-memory-tracking-fixes",
        area="Vulkan",
        title="Vulkan: Fix memory tracking bugs under --extra-gpu-memory-tracking",
    ),
    dict(
        pr=125548,
        branch="openxr-composition-layer-idempotent",
        area="OpenXR",
        title="OpenXR: Make composition layer registration idempotent",
    ),
    dict(
        pr=125551,
        branch="xr-skip-override-color-buffer",
        area="Rendering, XR",
        title="Don't allocate the render target color buffer for XR override targets",
    ),
    dict(
        pr=125552,
        branch="vulkan-viewport-index-layer",
        area="Vulkan",
        title="Vulkan: Register VK_EXT_shader_viewport_index_layer as optional",
    ),
    dict(
        pr=125553,
        branch="instance-uniform-slot-clear",
        area="Rendering",
        title="Clear instance uniform slots when the block is allocated",
    ),
    dict(
        pr=125555,
        branch="vrs-no-xr-shading-rate",
        area="Rendering, XR",
        title="VRS: Do not select the XR shading rate when there is no XR",
    ),
    dict(
        pr=125558,
        branch="mobile-alpha-scissor-blend",
        area="Mobile renderer",
        title="Mobile: Don't give alpha scissor surfaces a blending pipeline",
    ),
    dict(
        pr=125562,
        branch="dependency-release-unlink",
        area="Rendering",
        title="Unlink a Dependency from its trackers in release builds too",
    ),
    dict(
        pr=125565,
        branch="instance-params-keep-unresolved",
        area="Scene",
        title="Preserve unresolved instance shader parameters when saving scenes",
    ),
    dict(
        pr=125567,
        branch="autoload-before-script-mainloop",
        area="Core",
        title="Register autoload names before loading the --script main loop",
    ),
    dict(
        pr=125568,
        branch="mobile-pipeline-warmup",
        area="Mobile renderer",
        title="Mobile: Compile pipelines while no 3D viewport is drawing",
    ),
    dict(
        pr=125739,
        branch="texture-debug-usage-threadsafe",
        area="Rendering, Debugger",
        title="Fix Video RAM tab crashes when other threads create or free textures",
    ),
]

# Open upstream but left out for now. Move an entry to INCLUDE once its
# reason goes away; "why" is printed in flammable.md.
HOLD = [
    dict(
        pr=125740,
        branch="texture-debug-usage-rid-alloc",
        area="Core, Debugger",
        title="Fix Video RAM tab crashes with a lockless RID_Alloc init",
        why="Alternative fix for the same crash as #125739. Only one of the two can go in, "
        "and this branch uses #125739.",
    ),
    dict(
        pr=125571,
        branch="node3d-visible-in-tree-cache",
        area="Scene",
        title="Node3D: Cache parent visibility to make is_visible_in_tree() O(1)",
        why="Being reworked after review. Goes in once the new version is pushed.",
    ),
    dict(
        pr=116314,
        branch="XR_Capture",
        area="OpenXR, Rendering",
        title="Capture XR to Texture for grabbing full eye seamlessly using compositor",
        why="Being updated for current master. The update isn't built or tested yet.",
    ),
    dict(
        pr=100528,
        branch="add_uint64_conv",
        area="Core",
        title="Add Support for String to Uint64",
        why="Conflicts with current master. The rework isn't pushed yet.",
    ),
]

# Already in Godot master, so nothing to carry here.
MERGED = [
    dict(pr=125564, title="XRHandTracker: Zero-initialise hand joint flags", merged="2026-11-19"),
    dict(pr=125563, title="OpenXR: Check hand joint velocity flags instead of location flags", merged="2026-11-18"),
    dict(pr=125561, title="basis_universal: Fix -Wunused-value warnings in module glue", merged="2026-11-23"),
    dict(pr=125557, title="OpenXR: Stop repeating frame loop errors every frame", merged="2026-11-20"),
    dict(
        pr=125556,
        title="OpenXR: Only chain eye-tracked foveation properties when the extension is enabled",
        merged="2026-11-20",
    ),
    dict(pr=125549, title="Android: Fix unused variable warning when building without OpenGL 3", merged="2026-11-19"),
    dict(pr=120858, title="[Render] Crash Fix use-after-return instance shader parameter lists", merged="2026-07-02"),
    dict(pr=95253, title="OpenXR - Add Logitech Mx Ink Stylus Support", merged="2024-08-19"),
    dict(pr=85966, title="Expose a method to get hovered Control in Viewport", merged="2023-12-18"),
]
