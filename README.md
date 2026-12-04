# EasyMesh Batch Exporter for Blender

![License: GPL-3.0-or-later](https://img.shields.io/badge/License-GPL--3.0--or--later-blue.svg)
![Version: 1.8.0](https://img.shields.io/badge/Version-1.8.0-green.svg)
![Blender: 4.2+](https://img.shields.io/badge/Blender-4.2+-orange.svg)
![Large Mesh Support](https://img.shields.io/badge/Large%20Mesh-2M%2B%20Polygons-red.svg)

A streamlined Blender add-on designed for game development workflows. Batch export meshes, curves, and metaballs with game engine naming conventions, LOD hierarchy export, texture optimisation, and visual export indicators. Features robust modifier control and handles large, complex meshes (2M+ polygons) without crashes.

[![EasyMesh demo - Watch Video](https://cdn.loom.com/sessions/thumbnails/567dea7f7cf84f91939d159807d6659d-e7c0d4f2068a7d8d-full-play.gif)](https://www.loom.com/share/567dea7f7cf84f91939d159807d6659d?sid=dd68ecd1-58dc-43c4-b74b-cfeaa82f4553)

## Features

### 🚀 **Performance**

* **Large Mesh Support:** Handles meshes with 2+ million polygons
* **Fast FBX Export:** Axis conversion and scale are applied to the whole exported hierarchy in one pass, without rewriting custom normals
* **Fast Triangulation:** An optional method that leaves triangulation to the format exporter for much quicker dense-mesh exports

### 🎛️ **Advanced Modifier Control**

* **Flexible Modifier Application:** Choose which modifiers to apply during export:
  * **None:** Skip all modifiers for fastest performance
  * **Visible:** Apply only viewport-visible modifiers (default)
  * **Render:** Apply only render-enabled modifiers
* **Smart Processing:** Respects Blender's modifier visibility states

### 📦 **Batch Export**

* **Multi-Object Support:** Export meshes, curves, and metaballs simultaneously
* **Automatic Conversion:** Curves and metaballs are converted to meshes during export
* **Error Handling:** One failed object does not stop the batch; each failure is reported with its reason, and files that would overwrite each other are caught before anything is written
* **Check Before Export:** A **Check Export** button lists the files that will be written and anything that would stop or degrade the export, without exporting
* **Selection Preserved:** Your selection and active object are restored after every export
* **Multiple Formats:** FBX, OBJ, glTF (binary/JSON), USD, and STL support

### 🎚️ **Presets**

* **Built-in Presets:** Godot, Unity and Unreal presets set the format, units, axes, naming and collision convention for each engine in one click
* **Your Own Presets:** Save the current settings under a name, then rename, update or delete them later
* **Modified Indicator:** The panel shows when the current settings differ from the selected preset
* **Kept Across Updates:** Presets are stored in the extension's user folder, so updating the add-on does not overwrite them

### 🎮 **Game Engine Integration**

* **Naming Conventions:** Built-in support for game engine naming standards:
  * Enable the **Naming Convention** sub-panel (header checkbox) to apply prefix, suffix and an engine convention; when disabled, names are only sanitised
  * **Godot:** snake_case naming (my_mesh_name)
  * **Unity:** Capitalised_Words_With_Underscores
  * **Unreal Engine:** PascalCase naming (MyMeshName) with prefix preservation
* **LOD Hierarchy Export:** Export objects with LOD levels as structured hierarchies for Unity/Unreal workflows (FBX format only)
* **Custom Collision Meshes:** Parent collision meshes to your render mesh and export them in the same file, renamed for your engine (FBX/glTF):
  * **Unreal:** `UCX_`/`UBX_`/`USP_`/`UCP_` prefixes (convex/box/sphere/capsule)
  * **Godot:** `-convcolonly` / `-convcol` node suffixes
  * **Custom:** your own prefix/suffix (e.g. Unity colliders)
  * Shape is read from the source object's prefix; works in single, batch, and LOD-hierarchy exports
* **Attachment Points & Slots:** Parent empties to your render mesh to mark sockets (weapon mounts, effect anchors, etc.) and export them in the same file (FBX/glTF):
  * **Empty Filter:** Include all empty children, or only those matching a prefix (default `attach_`)
  * **Slot Empties:** Optionally auto-generate empties at child-mesh positions (default prefix `slot_`) to mark where parts attach
  * Enabled by default; works in single, batch, and LOD-hierarchy exports
* **Game-Ready Output:** Optimised for immediate use in game engines

### 🎯 **Precision Controls**

* **Transform Options:**
  * Zero object location before export
  * Custom export scale with format-specific handling
  * Configurable Forward and Up axes
* **Units Handling:** Seamless conversion between metres and centimetres
* **Naming System:** Custom prefixes and suffixes for organised file output

### 🔧 **Mesh Processing**

* **Triangulation:** Multiple methods (Beauty, Fixed, Alternate, Shortest Diagonal) with normal preservation, plus a **Fast** method that defers triangulation to the format exporter for much quicker dense-mesh exports
* **Smoothing Control:** Format-specific smoothing options (Face, Edge, Off)

### 📊 **LOD Generation & Hierarchy Export**

* **Automatic LODs:** Generate up to 4 levels of detail using Decimate modifier
* **Progressive Building:** For per-file LOD exports, each LOD is built from the previous one, which is faster and uses less memory
* **Symmetry Preservation:** Maintain model symmetry during decimation
* **Quality Control:** Individual ratio settings for each LOD level
* **Hierarchy Export Mode:** Export LODs as structured FBX hierarchies for game engines:
  * Creates `{ObjectName}_LODGroup.fbx` with a parent empty tagged as an FBX `LodGroup` node containing all LOD levels
  * LOD objects named as `{basename}_LOD0`, `{basename}_LOD1`, etc.
  * Each selected object processed individually (preserves separate LOD groups)
  * Imports into Unreal Engine as a **single Static Mesh with LODs** (enable "Import LODs" in the UE import dialog), and into Unity as a LOD group
* **Advanced Texture Optimisation:**
  * Automatic texture downscaling with customisable sizes per LOD
  * Aspect ratio preservation to prevent distortion
  * Format preservation (PNG for alpha, HDR for high dynamic range)
  * Normal map quality preservation (keeps higher resolution)
  * Compression quality control for lossy formats (0-100)
  * Smart resizing (no upscaling of small textures)

### 👁️ **Visual Feedback**

* **Export Indicators:** Optional viewport colour coding for recently exported objects
  * Green: Recently exported (< 1 minute)
  * Yellow: Previously exported (< 5 minutes)
  * Toggle on/off via checkbox for cleaner viewport when needed
* **Recent Exports Panel:** Interactive list of exported objects with selection

## Installation

### Method 1: Blender Extensions

1. In Blender, go to `Edit` > `Preferences...`.
2. Navigate to the `Get Extensions` tab.
3. Search for "EasyMesh Batch Exporter" and click the `Install` button.

You can also find the add-on directly on [Blender Extensions](https://extensions.blender.org/add-ons/easymesh-batch-exporter/).

### Method 2: Manual Installation

1. Download the latest release `.zip` file from the [Releases page](https://github.com/speculative-artefact/easymesh_batch_exporter/releases).
2. In Blender, go to `Edit` > `Preferences...`.
3. Navigate to the `Get Extensions` tab.
4. In the top right next to `Repositories`, click the `⌄` dropdown menu.
5. Choose `Install from Disk...` from the dropdown.
6. Navigate to where you downloaded the `.zip` file in step 1.
7. Select the `.zip` file and click `Install from Disk`.

## Usage

1. **Find the Panel:** The add-on's panel appears in the 3D Viewport's Sidebar (Press `N` key if hidden) under the "Exporter" tab.
2. **Select Objects:** Select one or more mesh, curve, or metaball objects you want to export in the 3D Viewport.
3. **Configure Settings:** Adjust the settings in the "EasyMesh Batch Exporter" panel:

   **Basic Settings**

   * **Export Path:** Choose the directory where files will be saved. The default (`//exported_meshes/`) is relative to the .blend file, so save the file first or choose an absolute path; the export is refused otherwise
   * **Presets:** Pick Godot, Unity, Unreal or one of your own presets to load a complete set of settings, including the format
     * **Save As:** Store the current settings as a new preset
     * **Save:** Update the selected preset with the current settings
     * **Rename / Delete:** Available for your own presets
     * **Reset:** Restore a built-in preset to its factory settings
     * A "Modified" warning appears while the settings differ from the selected preset
   * **Format:** Select output format (FBX, OBJ, glTF, USD, STL)
   * **glTF Batch Export:** (glTF only) Combine all selected meshes into a single file
     * **Enabled by default** - Perfect for Godot imports
     * Uses collection name for filename (or first object's name as fallback)
     * Disable to export each mesh as a separate file
     * Compatible with LOD generation
   * **Coordinate System:** Set Forward and Up axes for your target application
   * **Scale & Units:** Set global scale and choose between metres/centimetres
   * **Smoothing:** Select smoothing method (Face, Edge, Off) for supported formats

   **Transform & Processing**

   * **Zero Location:** Set object location to (0,0,0) before export
   * **Modifier Mode:** Choose which modifiers to apply:
     * **None:** Skip all modifiers (fastest, export base mesh only)
     * **Visible:** Apply viewport-visible modifiers (recommended)
     * **Render:** Apply render-enabled modifiers (most complete)
   * **Triangulate:** Optional mesh triangulation with method selection and normal preservation

   **File Naming & Game Engine Support**

   * **Prefix/Suffix:** Add custom text to exported filenames for organisation
   * **Naming Convention:** Enable the sub-panel (header checkbox) to apply prefix, suffix and a game engine specific naming convention. When disabled, filenames are only sanitised (no prefix/suffix or convention applied):
     * **Godot:** snake_case (my_mesh_name)
     * **Unity:** Capitalised_Words_With_Underscores
     * **Unreal Engine:** PascalCase (MyMeshName)

   **LOD Generation (Optional)**

   * **Quick LODs:** Enable in sub-panel header to generate up to 4 detail levels
   * **Export as Hierarchy:** Create structured LOD groups for Unity/Unreal workflows
   * **Symmetry:** Maintain model symmetry during decimation
   * **Resize Textures:** Enable automatic texture optimisation for LODs
   * **Texture Settings** (when resizing enabled):
     * **Compression:** Quality setting for lossy formats like JPEG (0-100)
     * **Preserve Normal Maps:** Keep normal maps at higher resolution
     * **LOD Texture Sizes:** Customisable max size for each LOD (8K to 128px)
   * **Ratios:** Individual mesh decimation settings for each LOD level
   * Note: LOD0 = base mesh, LOD1-4 = progressively optimised versions

4. **Check (Optional):** Click "Check Export" to see what will happen before anything is written:
   * The files that will be created, and how many already exist and will be replaced
   * Problems that stop the export: nothing exportable selected, an unusable export path, or two objects that would write the same file
   * Warnings: modifiers that cannot be applied (shape keys, or a missing target object), meshes with no faces, attachment points, slots or collisions that the format (OBJ, USD, STL) or a per-file LOD export leaves out, and selected collision meshes that will not be exported
5. **Export:** Click the "Export Objects" button (text changes based on selection type)
6. **Monitor Progress:**
   * Real-time progress in Blender's status bar
   * Status messages reported in Blender's info area, including the reason for any object that could not be exported

## Performance & Large Mesh Handling

### 💡 **Performance Tips**

#### For Large Meshes (500K+ polygons)

* **Use "None" modifiers:** Skip modifier application for fastest export
* **Close other applications:** Maximise available system memory
* **Export in batches:** Process fewer objects at once to reduce memory pressure

#### For Very Large Meshes (1M+ polygons)

* **Strongly recommend "None" modifiers:** Avoid modifier processing when possible
* **Single object exports:** Export one object at a time for maximum stability
* **LOD generation:** Use LODs to create multiple resolution versions efficiently

#### Modifier Application Guidelines

* **"None":** Best performance, exports base mesh without any modifications
* **"Visible":** Good balance of functionality and performance (default)
* **"Render":** Most complete but may impact performance on large meshes

## Export Indicators

* After an object is successfully exported (including all its LODs if enabled), it will be marked in the viewport.
  * **Green:** Object exported within the last minute (`FRESH`).
  * **Yellow:** Object exported within the last 5 minutes (`STALE`).
  * **Normal Colour:** Object export indicator has expired, or indicators were cleared.
* **Toggle Location:** The export indicators checkbox is conveniently located in the header of the "Recent Exports" panel.
* **Visibility:** To see these colours in the 3D Viewport, ensure you are in **Solid** display mode and that the **Shading -> Colour** type is set to **Object**.
    [[Viewport Shading Docs]](https://docs.blender.org/manual/en/latest/editors/3dview/display/shading.html#solid)
* **Recent Exports Panel:** When indicators are enabled, shows a list of recently exported objects (still FRESH or STALE). Clicking the icon selects the object.
* **Clear Indicators:** The "Clear All Export Indicators" button at the bottom of the "Recent Exports" panel will immediately remove the status from all objects and restore their original viewport colours.
* **Auto-Clear:** Unchecking the indicators checkbox immediately clears all existing indicators from the viewport.

## Support Development

If you find EasyMesh Batch Exporter useful in your workflow, consider supporting continued development:

[![Ko-fi](https://img.shields.io/badge/Ko--fi-Support%20Development-FF5E5B?style=for-the-badge&logo=ko-fi&logoColour=white)](https://ko-fi.com/speculative_artefact)

Thank you!
