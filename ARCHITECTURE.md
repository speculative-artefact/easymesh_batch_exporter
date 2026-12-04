# EasyMesh Batch Exporter: Technical Architecture

How the add-on is put together, for anyone changing the code. It describes structure and
the reasons behind it; function-level detail lives in the docstrings. Line numbers are
deliberately left out because they go stale.

This file is kept out of the published package (see `paths_exclude_pattern` in
`blender_manifest.toml`).

## Contents

- [Modules](#modules)
- [The export pipeline](#the-export-pipeline)
- [Export modes](#export-modes)
- [Names](#names)
- [Transforms and the FBX export space](#transforms-and-the-fbx-export-space)
- [Children: attachment empties, slots and collisions](#children-attachment-empties-slots-and-collisions)
- [LODs and textures](#lods-and-textures)
- [Pre-flight check](#pre-flight-check)
- [Errors and reporting](#errors-and-reporting)
- [Presets](#presets)
- [Export indicators](#export-indicators)
- [Packaging rules](#packaging-rules)
- [Testing](#testing)
- [Known limitations](#known-limitations)

---

## Modules

| Module | Responsibility |
| --- | --- |
| `__init__.py` | Registration only. Order: properties, built-in presets, operator and panel classes, export indicators. Unregistration runs in reverse. |
| `properties.py` | `MeshExporterSettings` (stored at `bpy.types.Scene.mesh_exporter`) and the preset selector's item cache. |
| `operators.py` | Everything that exports: helpers, the pipeline, `MESH_OT_batch_export`, and the preset operators. By far the largest module. |
| `panels.py` | The sidebar panels in the 3D Viewport ("Exporter" tab). Reads state, never changes it. |
| `export_indicators.py` | Viewport colour markers for recently exported objects, driven by a timer. |
| `builtin_presets.py` | Factory data for the Godot, Unity and Unreal presets. |
| `presets/` | The same presets as JSON, shipped as seed files. Must match `builtin_presets.py`. |

There is no logging. User feedback goes through `self.report()` in operators only. A
module-level logger was one of the reasons the extension was once delisted, so do not add
one back.

---

## The export pipeline

Every export mode runs the same steps and differs only in how LODs are laid out and how
the file is written. The shared pieces are:

- **`ExportItem`**: holds the temporary objects made for one source object (the export
  copy, attachment and slot empties, collision copies, LOD objects, other temporaries) and
  removes them all in `cleanup()`. The user's object is never modified.
- **`_prepare_item`**: makes the export copy. In order: copy the object (curves and
  metaballs are converted to meshes), apply modifiers, name it and bake its transform
  (`setup_export_object`), triangulate. Modifiers go first so they evaluate in the
  object's own local space, as they do in the viewport.
- **`attach_export_children`**: adds copies of attachment empties, generated slot empties
  and collision meshes as children of the export copy.
- **`make_lod_object`**: builds one LOD level, either in place or as a separate copy.
- **`export_object`**: writes one object (plus any extra objects) to a file in the chosen
  format.

`MESH_OT_batch_export.execute` does the following:

1. `_validate_export_setup`: checks the path and selection. Recognised collision children
   whose parent is also selected
   are dropped from the list (`get_exportable_objects`) so they are never exported on
   their own.
2. `_check_filename_clashes`: cancels before writing anything if two objects would
   produce the same file name (compared case-insensitively).
3. Records the selection and active object.
4. Runs the per-object method for the mode (see below). An exception from one object is
   recorded as a failure and the loop carries on.
5. Restores the selection in a `finally` block.
6. Reports each failure and warning, then a summary.

---

## Export modes

| Mode | When | Method | Output |
| --- | --- | --- | --- |
| Single | LODs off | `_process_single_export` | One file per object |
| Per-file LOD | LODs on, hierarchy off | `_process_lod_export` | `<name>_LOD00`, `_LOD01`, ... one file each |
| LOD group | LODs on, hierarchy on (FBX only) | `_process_object_hierarchy_export` | `<name>_LODGroup.fbx`: a parent empty tagged as an FBX `LodGroup` with every LOD beneath it |
| Combined glTF | glTF, batch mode "combine", more than one object | `_process_batch_gltf_export` | One file holding every object |

Per-file LOD and combined glTF build LODs progressively (each from the previous one) via
`_add_progressive_lods`. The LOD group mode decimates each level from the full mesh.

---

## Names

**File and object names** come from `resolve_export_base_name`, which applies the prefix,
suffix and engine convention when the Naming Convention panel is enabled
(`resolve_naming`), and only sanitises the name otherwise.

| Convention | Style | Example |
| --- | --- | --- |
| (off) | Sanitised only | `My/Mesh*Name` to `My_Mesh_Name` |
| Godot | snake_case | `MyMeshName` to `my_mesh_name` |
| Unity | Capitalised_Words | `my mesh name` to `My_Mesh_Name` |
| Unreal | PascalCase, known prefixes kept | `SM_my_cool_mesh` to `SM_MyCoolMesh` |

**The unique-name problem.** Blender does not allow two datablocks with the same name, so
an export copy cannot simply take the name its source object already holds. The copy
would be written to the file as `Name.001`. Two helpers solve this:

- `set_export_name(obj, name)` stores the wanted name in a custom property rather than
  renaming straight away.
- `exact_export_names(objects)` is a context manager used around the exporter call. It
  temporarily moves the user's datablock aside, gives the copy (and its mesh data) the
  exact name, and puts everything back on exit. A name already held by another object in
  the same export is left alone, so the second gets Blender's usual numeric suffix
  rather than the temporary one.

---

## Transforms and the FBX export space

`bake_object_transform` unparents the export copy and bakes its world rotation, scale and
shear into the mesh, keeping only the world location. Constraints and animation are
removed from the copy afterwards so the exporter cannot apply them a second time.

`transform_mesh_data` is the one place meshes are transformed. It handles two cases
`Mesh.transform` does not:

- **Mirroring** (negative determinant): the faces are flipped as well, or the mesh would
  turn inside out.
- **Custom normals**: under mirroring, non-uniform scale or shear they are read,
  transformed by the inverse transpose and written back to the right corners. Under a
  rotation with uniform positive scale Blender keeps them in step on its own, so they are
  left untouched. This matters for speed: writing custom normals costs far more than the
  transform itself on a dense mesh.

**FBX.** `baked_fbx_export_space` converts the whole exported hierarchy into the target
axis system and scale before the exporter runs, then restores it. Every mesh gets the
conversion matrix M baked in, and every object's local transform T becomes M T M^-1, so
children stay in step with the geometry. The exporter is then run with neutral settings
(`use_space_transform=False`, `bake_space_transform=False`, `apply_unit_scale=False`,
`FBX_SCALE_NONE`, `global_scale=1/100`), which keeps `UnitScaleFactor` at 1.0 so Unreal
imports at the right size. Both the per-object path and the LOD group path use it; do not
let them drift apart again.

---

## Children: attachment empties, slots and collisions

These are exported in the same file as their render mesh so the engine binds them on
import. Only FBX and glTF keep the node hierarchy this needs.

- **Attachment empties**: empty children of the source, all of them or only those with a
  prefix (default `attach_`).
- **Slot empties**: generated at the positions of child meshes (default prefix `slot_`).
- **Collision meshes**: mesh children found by `get_collision_meshes`, either by prefix
  (`UCX_`, `UBX_`, `USP_`, `UCP_`, which sets the shape) or all mesh children.

Collision names follow `mesh_export_collision_profile`:

| Profile | Result |
| --- | --- |
| None | The collision keeps its authored name |
| Unreal | Shape prefix and index, for example `UCX_MyMesh_00` |
| Godot | `-convcolonly` or `-convcol` suffix (all shapes export as convex) |
| Custom | User prefix and suffix, with no index |

---

## LODs and textures

LODs are made with the Decimate modifier (`apply_decimate_modifier`), with optional
symmetry. `lod_ratios` reads the per-level ratios; `calculate_progressive_ratio` turns a
target ratio into the ratio to apply to the previous level.

When texture resizing is on, `save_external_textures` writes downscaled copies for LOD1
and later, keeping aspect ratio, never upscaling, keeping PNG for alpha and HDR formats
for high dynamic range, and optionally holding normal maps at a higher resolution.
Material references are pointed at the resized images for the export and restored
afterwards (`restore_material_references`).

---

## Pre-flight check

`run_preflight_check` works out what an export would write and what would go wrong, and
returns a `PreflightResult` (objects, file names, errors, warnings, notes). It changes
nothing: no folder is created and no object is touched. `MESH_OT_export_preflight` shows
the result in a popup.

The check and the export share their helpers, so they cannot disagree about the basics:
`get_exportable_objects`, `is_lod_hierarchy_export`, `is_combined_gltf_export`,
`find_filename_clashes` and `resolve_export_base_name`. `planned_export_files` must be
kept in step with the file names each export mode writes.

`find_unappliable_modifiers` predicts, without applying anything, the modifiers the
export will have to leave out. It covers the usual causes only (shape keys, and modifiers
Blender disables for want of a target, listed in `MODIFIER_REQUIRED_TARGETS`), so a clean
check does not guarantee every modifier applies.

---

## Errors and reporting

```text
MeshExportError
├── ValidationError     Bad input; reported as a warning, export cancelled
├── ResourceError       Path, file or preset problems
├── ProcessingError     A mesh operation failed
└── ExportFormatError   The format exporter failed or wrote no file
```

- Failures are collected as `(name, reason)` pairs, with the reason shortened by
  `describe_error`, and each is reported to the user. They are never swallowed.
- Problems that do not stop an export (a modifier that could not be applied, for example)
  go into the operator's warnings list and are reported the same way.
- `export_object` raises rather than returning a flag, and checks that the exporter
  really wrote a file.
- Catch specific exception types. Broad `except Exception` is kept only at the outer
  per-object boundary, where one object's failure must not stop the batch.

---

## Presets

A preset is a JSON file holding the whole settings state, including the format.

- **Storage**: `get_preset_directory` returns the extension's user folder, which Blender
  keeps across updates. The `presets/` folder inside the package is read-only seed data;
  `initialise_builtin_presets` copies from it on registration without overwriting
  anything that exists.
- **Built-in presets** (Godot, Unity, Unreal) can be reset to the data in
  `builtin_presets.py` but not renamed or deleted.
- **Reading**: `read_preset_settings` caches by file and, for built-in presets, overlays
  the file on the factory defaults so settings added in a later version get a value.
  `clear_preset_settings_cache` must be called whenever a preset file changes.
- **Modified indicator**: the panel calls `settings_match_preset` on every draw, which
  compares the live settings with the preset (floats with a tolerance). No "modified"
  flag is stored.

When adding a setting, add it to `builtin_presets.py` and regenerate the three JSON files
so they stay equal.

---

## Export indicators

After a successful export, `mark_object_as_exported` stamps the source object with a
timestamp and tints it in the viewport: green for the first minute, yellow up to five
minutes, then back to its original colour.

- A persistent `bpy.app.timers` callback updates statuses and redraws.
- A short-lived cache of stamped objects avoids scanning every object on each tick.
- State lives in custom properties on the object (`mesh_export_timestamp`,
  `mesh_export_status`, `mesh_exporter_original_colour`), so it is saved with the file.
- Turning the option off clears every indicator at once.

---

## Packaging rules

Only runtime code ships. See `CLAUDE.md` for the full rules; in short:

- Test, lint, CI and editor configuration must be physically absent from the repository
  at build time, not just listed in `paths_exclude_pattern`.
- No logging set up at module level.
- Before publishing, build with `blender --command extension build` and check the zip
  holds only the runtime `.py` modules, `presets/`, `LICENSE` and `README.md`.

---

## Testing

There is no test suite in the repository, by design (see above). Changes are checked with
scripts kept outside it, run in headless Blender:

```sh
blender -b --factory-startup --python /path/outside/repo/test_script.py
```

The approach that has caught the most regressions is a fingerprint comparison: export a
set of scenarios, re-import each file, and compare names, parents, world matrices, vertex
and polygon counts, bounds, materials and normals with a run from before the change. Also
compare the scene itself before and after, to catch leaked objects, changed selection and
leftover custom properties.

Scenarios worth covering: every format; every export mode; centimetre and metre units
with different axis settings; Zero Location on and off; mirrored objects and custom
normals; shape keys; curves and metaballs; attachment empties, slots and collisions under
each collision profile; two objects that would produce the same name.

---

## Known limitations

- Per-file LOD exports do not include attachment empties or collisions.
- The LOD group mode decimates every level from the full mesh, and does not resize
  textures per LOD.
- Custom collision naming has no index, so two collisions on one object get the same name
  and the second is exported with a numeric suffix.
- At most four LOD levels.
- Export indicators are stored on objects and therefore saved in the `.blend` file.
