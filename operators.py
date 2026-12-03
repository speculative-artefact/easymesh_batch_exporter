# operators.py
"""
Contains Blender operators for the Mesh Exporter add-on.
Handles batch export of selected mesh objects, including LOD generation,
texture compression, and cleanup of temporary objects.
"""

import bpy
import bmesh
import os
import shutil
import time
import contextlib
import re
import math
import json

import numpy as np
from datetime import datetime
from mathutils import Matrix
from bpy_extras.io_utils import axis_conversion
from typing import Optional, Tuple, List, Iterator, Any
from bpy.types import Operator, Object, Mesh, Context
from bpy.props import StringProperty
from . import export_indicators
from . import builtin_presets


# --- Constants ---
EXPORT_TIME_PROP = "mesh_export_timestamp"
EXPORT_STATUS_PROP = "mesh_export_status"

# Memory management thresholds
# These values are based on typical workstation memory (16-32GB) and
# observed performance characteristics during mesh processing operations.
# At 500K+ polygons, memory fragmentation becomes noticeable.
# At 1M+ polygons, aggressive GC prevents out-of-memory errors.
LARGE_MESH_THRESHOLD = 500000  # 500K polygons - trigger basic optimisation
VERY_LARGE_MESH_THRESHOLD = 1000000  # 1M polygons - trigger aggressive GC

# Cache and interval constants
CACHE_UPDATE_INTERVAL = (
    10.0  # Seconds between cache refreshes (balances performance vs freshness)
)
DEFAULT_GC_INTERVAL = 5.0  # Default minimum seconds between GC calls (prevents stutter)

# Unit conversion constants
METERS_TO_CENTIMETERS = (
    100.0  # Conversion factor from metres (Blender default) to centimetres
)

# File naming constants
MAX_FILENAME_LENGTH = 100  # Conservative limit to avoid filesystem issues across OS
FILENAME_TRUNCATE_SUFFIX = "..."  # Suffix appended to truncated names

# A trailing LOD suffix on a source object's name (e.g. "Rock_LOD1")
LOD_SUFFIX_PATTERN = re.compile(r"_LOD\d+$")

# Custom property holding the name a temporary export object must have in the
# exported file, and the suffix given to a user's datablock while it lends
# that name to the export copy (see exact_export_names).
EXPORT_NAME_PROP = "easymesh_export_name"
DISPLACED_NAME_SUFFIX = ".easymesh_tmp"

# USD texture downscale size for each LOD level
USD_LOD_DOWNSCALE_SIZES = {1: "2048", 2: "1024", 3: "512", 4: "256"}

# Reporting limits
MAX_REASON_LENGTH = 200  # Characters of an error reason shown to the user
MAX_REPORTED_ISSUES = 10  # Failures/warnings listed individually per export

# Known Unreal Engine prefixes (used in naming convention)
# See: https://docs.unrealengine.com/5.0/en-US/asset-naming-conventions-in-unreal-engine/  # noqa: E501
UNREAL_KNOWN_PREFIXES = {
    "SM",  # Static Mesh
    "SK",  # Skeletal Mesh
    "BP",  # Blueprint
    "M",  # Material
    "T",  # Texture
    "MT",  # Material Template
    "MI",  # Material Instance
    "A",  # Animation
    "S",  # Sound
    "E",  # Effect/Particle System
    "W",  # Widget
    "P",  # Physics Asset
}

# Collision mesh constants
# Source-name prefix on the Blender object -> collision shape. Authored by the
# user (Unreal's own collision vocabulary); the prefix both detects a child as a
# collision and signals its shape. See:
# https://docs.unrealengine.com/5.0/en-US/setting-up-collisions-with-static-meshes-in-unreal-engine/  # noqa: E501
COLLISION_SHAPE_PREFIXES = {
    "UCX_": "CONVEX",  # Convex hull
    "UBX_": "BOX",  # Box primitive
    "USP_": "SPHERE",  # Sphere primitive
    "UCP_": "CAPSULE",  # Capsule primitive
}
# Godot encodes collision as a node-name suffix and has no primitive shapes, so
# every shape maps to convex on export.
GODOT_COLLISION_SUFFIX_ONLY = "-convcolonly"  # Collision only (not rendered)
GODOT_COLLISION_SUFFIX_VISUAL = "-convcol"  # Collision + rendered visual

# Preset system constants
MAX_PRESET_NAME_LENGTH = 50  # Maximum characters for preset names
PRESET_FILE_EXTENSION = ".json"  # File extension for preset files
PRESET_DIRECTORY_NAME = "presets"  # Directory name for storing presets


# --- Custom Exceptions ---


class MeshExportError(Exception):
    """Base exception for mesh export operations."""

    pass


class ValidationError(MeshExportError):
    """Raised when input validation fails."""

    pass


class ResourceError(MeshExportError):
    """Raised when resource operations fail (files, memory, etc.)."""

    pass


class ProcessingError(MeshExportError):
    """Raised when mesh processing operations fail."""

    pass


class ExportFormatError(MeshExportError):
    """Raised when export format operations fail."""

    pass


# --- Context Managers for Safe Resource Management ---


@contextlib.contextmanager
def temporary_mesh(
    mesh_data: Optional[Mesh], name: str = "temp_mesh"
) -> Iterator[Optional[Mesh]]:
    """Context manager for temporary mesh data that ensures cleanup.

    Args:
        mesh_data: The mesh data to manage
        name: Name identifier for diagnostics

    Yields:
        The mesh data object
    """
    try:
        yield mesh_data
    finally:
        if mesh_data:
            try:
                bpy.data.meshes.remove(mesh_data)
            except (ReferenceError, RuntimeError):
                pass


@contextlib.contextmanager
def temporary_object(
    obj: Optional[Object], name: Optional[str] = None
) -> Iterator[Optional[Object]]:
    """Context manager for temporary objects that ensures cleanup.

    Args:
        obj: The Blender object to manage
        name: Name identifier for diagnostics (uses obj.name if not provided)

    Yields:
        The object
    """
    obj_name = name or (obj.name if obj else "unknown")
    try:
        yield obj
    finally:
        cleanup_object(obj, obj_name)


@contextlib.contextmanager
def temporary_image_file(filepath: str) -> Iterator[str]:
    """Context manager for temporary image files that ensures cleanup.

    Args:
        filepath: Path to the temporary file

    Yields:
        The filepath
    """
    try:
        yield filepath
    finally:
        if filepath and os.path.exists(filepath):
            try:
                os.remove(filepath)
            except OSError:
                pass


# --- Memory Management Utilities ---


class MemoryManager:
    """Centralised memory management to avoid excessive gc.collect() calls."""

    _last_gc_time: float = 0
    _gc_interval: float = (
        DEFAULT_GC_INTERVAL  # Minimum seconds between gc.collect() calls
    )
    _pending_cleanup: bool = False
    _adaptive_mode: bool = True  # Whether to adjust interval based on mesh size

    @classmethod
    def set_gc_interval(cls, interval: float) -> None:
        """Set the minimum garbage collection interval.

        Args:
            interval: Minimum seconds between GC calls (must be positive)
        """
        if interval > 0:
            cls._gc_interval = interval
        else:
            pass

    @classmethod
    def set_adaptive_mode(cls, enabled: bool) -> None:
        """Enable or disable adaptive GC interval based on mesh size.

        Args:
            enabled: Whether to enable adaptive mode
        """
        cls._adaptive_mode = enabled

    @classmethod
    def request_cleanup(cls, force: bool = False, poly_count: int = 0) -> None:
        """Request garbage collection, but throttle to avoid performance issues.

        Args:
            force: If True, bypass throttling and force immediate collection
            poly_count: Number of polygons being processed (for adaptive mode)
        """
        current_time = time.time()

        # Adaptive interval based on mesh size
        effective_interval = cls._gc_interval
        if cls._adaptive_mode and poly_count > 0:
            if poly_count > VERY_LARGE_MESH_THRESHOLD:  # 1M+ polygons
                effective_interval = max(
                    2.0, cls._gc_interval * 0.5
                )  # More frequent GC
            elif poly_count > LARGE_MESH_THRESHOLD:  # 500K+ polygons
                effective_interval = max(3.0, cls._gc_interval * 0.75)

        if force or (current_time - cls._last_gc_time) >= effective_interval:
            import gc

            gc.collect()
            cls._last_gc_time = current_time
            cls._pending_cleanup = False
        else:
            cls._pending_cleanup = True

    @classmethod
    def cleanup_if_pending(cls) -> None:
        """Perform cleanup if it was previously deferred."""
        if cls._pending_cleanup:
            cls.request_cleanup(force=True)


class MeshOperations:
    """Common mesh operations to reduce code duplication."""

    @staticmethod
    def update_mesh_data(
        obj: Optional[Object], with_memory_cleanup: bool = False
    ) -> None:
        """Update mesh data and optionally trigger memory cleanup for large meshes.

        Args:
            obj: The object whose mesh data to update
            with_memory_cleanup: Whether to trigger garbage collection for large meshes
        """
        if not obj or not obj.data:
            return

        obj.data.update()

        if with_memory_cleanup:
            poly_count = len(obj.data.polygons) if hasattr(obj.data, "polygons") else 0
            if poly_count > LARGE_MESH_THRESHOLD:
                MemoryManager.request_cleanup(poly_count=poly_count)

    @staticmethod
    def update_view_layer() -> None:
        """Update view layer with error handling."""
        try:
            bpy.context.view_layer.update()
        except (AttributeError, RuntimeError):
            pass

    @staticmethod
    def safe_operator_call(
        operator_func: Any, error_msg: str = "Operator call failed", **kwargs: Any
    ) -> Tuple[bool, Optional[set]]:
        """
        Safely call a Blender operator with context validation.

        Args:
            operator_func: The operator function to call (e.g., bpy.ops.object.mode_set)
            error_msg: Error message to log if operator fails
            **kwargs: Keyword arguments to pass to the operator

        Returns:
            tuple: (success: bool, result_set: set or None)
        """
        try:
            # Check if we have a valid context
            if not bpy.context.view_layer:
                return (False, None)

            result = operator_func(**kwargs)
            return (True, result)
        except (AttributeError, RuntimeError, TypeError) as e:
            return (False, None)

    @staticmethod
    def safe_mode_set(obj: Optional[Object], mode: str) -> bool:
        """Safely set object mode with error handling.

        Args:
            obj: The object to change mode for
            mode: The target mode ('OBJECT', 'EDIT', etc.)

        Returns:
            True if mode was changed successfully, False otherwise
        """
        if not obj:
            return False

        try:
            current_mode = obj.mode
            if current_mode != mode:
                success, _ = MeshOperations.safe_operator_call(
                    bpy.ops.object.mode_set,
                    f"Failed to set mode {mode} on {obj.name}",
                    mode=mode,
                )
                return success
        except (ReferenceError, AttributeError, RuntimeError):
            return False
        return False


# --- Memory Optimisation Functions ---


def optimise_for_large_mesh(obj: Optional[Object]) -> bool:
    """
    Memory optimisation for large meshes.

    Args:
        obj: The mesh object to optimise

    Returns:
        True if optimisation was applied, False otherwise
    """
    if not obj or obj.type != "MESH" or not obj.data:
        return False

    poly_count = len(obj.data.polygons)
    if poly_count > LARGE_MESH_THRESHOLD:
        MeshOperations.update_mesh_data(obj, with_memory_cleanup=True)
        return True
    return False


# --- Attachment Points & Slot Empties Functions ---


def get_attachment_empties(obj: Object, scene_props) -> List[Object]:
    """
    Get empty children of an object that should be included as attachment points.

    Args:
        obj: The parent object to get empty children from
        scene_props: Scene properties containing filter settings

    Returns:
        List of empty objects matching the filter criteria

    Examples:
        >>> empties = get_attachment_empties(mesh_obj, scene_props)
        >>> # Returns all empties if filter is "ALL"
        >>> # Returns only "attach_*" empties if filter is "PREFIXED"
    """
    if not obj or not scene_props.mesh_export_include_empties:
        return []

    empties = []
    for child in obj.children:
        if child.type != "EMPTY":
            continue

        # Apply filter
        if scene_props.mesh_export_empty_filter == "ALL":
            empties.append(child)
        elif scene_props.mesh_export_empty_filter == "PREFIXED":
            prefix = scene_props.mesh_export_empty_prefix
            if child.name.startswith(prefix):
                empties.append(child)

    if empties:
        pass

    return empties


def create_slot_empties(obj: Object, scene_props, context: Context) -> List[Object]:
    """
    Create slot empties at the position of each mesh child object.

    These empties mark where child meshes attach to the parent, useful for
    game engines that need to know attachment positions without including
    the child meshes in the export.

    Args:
        obj: The parent object to create slot empties for
        scene_props: Scene properties containing slot settings
        context: Blender context

    Returns:
        List of newly created slot empty objects

    Examples:
        >>> slots = create_slot_empties(parent_mesh, scene_props, context)
        >>> # Creates slot_ChildMesh empty at ChildMesh's position
    """
    if not obj or not scene_props.mesh_export_create_slots:
        return []

    slot_empties = []
    slot_prefix = scene_props.mesh_export_slot_prefix
    convention = resolve_naming(scene_props)[2]

    for child in obj.children:
        # Only create slots for mesh children (not empties or other types)
        if child.type not in ("MESH", "CURVE", "META"):
            continue

        # Apply naming convention to child name for the slot
        child_name_converted = apply_naming_convention(child.name, convention)
        slot_name = f"{slot_prefix}{child_name_converted}"

        # Create empty at child's location
        empty = bpy.data.objects.new(slot_name, None)
        set_export_name(empty, slot_name)
        empty.empty_display_type = "PLAIN_AXES"
        empty.empty_display_size = 0.5

        # Link to collection
        context.collection.objects.link(empty)

        # Copy the child's world transform relative to parent
        # This preserves the local offset from parent
        empty.matrix_world = child.matrix_world.copy()

        slot_empties.append(empty)

    if slot_empties:
        pass

    return slot_empties


def attach_export_child(child: Object, export_obj: Object, source_obj: Object,
                        child_world: Matrix) -> None:
    """Parent a temporary child (empty, slot or collision) to an export copy.

    setup_export_object bakes the source object's full world 3x3 matrix
    (rotation, scale, shear and delta transforms) into the export copy's mesh, so the copy's local axes line up with the world and
    its origin sits where the source object's origin was. Any location change
    and export scale it applies act on the whole hierarchy, so a child placed
    at its world offset from the source origin keeps the same position
    relative to the exported geometry.

    The offset is computed from the source object rather than from the export
    copy's matrix_world, which Blender does not refresh until the next
    depsgraph update.

    Args:
        child: The temporary object to parent
        export_obj: The export copy it attaches to
        source_obj: The user's original object the export copy was made from
        child_world: The child's world matrix in the user's scene
    """
    child.parent = export_obj
    child.matrix_parent_inverse = Matrix.Identity(4)
    child.matrix_basis = (
        Matrix.Translation(-source_obj.matrix_world.translation) @ child_world
    )


def copy_empty_for_export(
    empty_obj: Object,
    parent_obj: Optional[Object],
    context: Context,
    convention: str = "DEFAULT",
    source_obj: Optional[Object] = None,
) -> Object:
    """
    Create a copy of an empty object for export with optional parent relationship.

    The copy preserves the local transform relative to the parent.

    Args:
        empty_obj: The empty object to copy
        parent_obj: The parent object to set (or None for no parent)
        context: Blender context
        convention: Naming convention to apply to the empty name
        source_obj: The original object parent_obj was copied from. Required
            when parent_obj is given.

    Returns:
        The newly created empty copy

    Examples:
        >>> empty_copy = copy_empty_for_export(
        ...     attach_point, export_mesh, context, "GODOT"
        ... )
        >>> # Creates "attach_point" copy parented to export_mesh
    """
    # Apply naming convention to empty name
    new_name = apply_naming_convention(empty_obj.name, convention)

    # Create new empty with same display settings
    empty_copy = bpy.data.objects.new(new_name, None)
    set_export_name(empty_copy, new_name)
    empty_copy.empty_display_type = empty_obj.empty_display_type
    empty_copy.empty_display_size = empty_obj.empty_display_size

    # Link to collection
    context.collection.objects.link(empty_copy)

    # Set parent and preserve the offset from the source object
    if parent_obj:
        attach_export_child(
            empty_copy, parent_obj, source_obj, empty_obj.matrix_world.copy()
        )
    else:
        # No parent - just copy world transform
        empty_copy.matrix_world = empty_obj.matrix_world.copy()


    return empty_copy


def get_collision_meshes(
    obj: Object, scene_props
) -> List[Tuple[Object, str]]:
    """
    Get mesh children of an object that should be exported as collision meshes.

    Collision meshes ride along in the same file as their render mesh so the
    target engine can auto-bind them on import. Shape is read from the source
    object's name prefix (UCX_/UBX_/USP_/UCP_).

    Args:
        obj: The parent (render) object to get collision children from
        scene_props: Scene properties containing collision settings

    Returns:
        List of (collision_object, shape) tuples. Shape is one of
        "CONVEX"/"BOX"/"SPHERE"/"CAPSULE".

    Examples:
        >>> get_collision_meshes(cube, scene_props)
        >>> # [(UCX_Cube, "CONVEX"), (UBX_Cube, "BOX")] in PREFIXED mode
        >>> # [(child1, "CONVEX"), (child2, "CONVEX")] in ALL mode
    """
    if not obj or not scene_props.mesh_export_include_collisions:
        return []

    collisions = []
    for child in obj.children:
        if child.type != "MESH":
            continue

        if scene_props.mesh_export_collision_filter == "ALL":
            # Every mesh child becomes a convex collision.
            collisions.append((child, "CONVEX"))
        else:  # PREFIXED
            # Match the source-name prefix; the prefix also sets the shape.
            for prefix, shape in COLLISION_SHAPE_PREFIXES.items():
                if child.name.startswith(prefix):
                    collisions.append((child, shape))
                    break

    if collisions:
        pass

    return collisions


def resolve_collision_profile(scene_props) -> str:
    """
    Return the active collision convention.

    The convention is now chosen explicitly (typically via the active preset),
    so this is a direct passthrough kept as the single resolution point.

    Args:
        scene_props: Scene properties containing collision settings

    Returns:
        One of "NONE", "UNREAL", "GODOT", "CUSTOM".
    """
    return scene_props.mesh_export_collision_profile


def resolve_naming(scene_props) -> tuple[str, str, str]:
    """
    Return (prefix, suffix, convention), honouring the naming-enabled toggle.

    When the feature is disabled, behaves like the old "None" convention:
    no prefix/suffix and convention "DEFAULT" (sanitise-only).

    Args:
        scene_props: Scene properties containing naming settings

    Returns:
        Tuple of (prefix, suffix, convention) ready for use during export.
    """
    if not scene_props.mesh_export_naming_enabled:
        return "", "", "DEFAULT"
    return (
        scene_props.mesh_export_prefix,
        scene_props.mesh_export_suffix,
        scene_props.mesh_export_naming_convention,
    )


def apply_collision_naming(
    render_name: str, shape: str, index: int, scene_props, original_name: str
) -> str:
    """
    Build the exported name for a collision mesh per the active convention.

    Args:
        render_name: The render mesh's already-converted export base name, so the
            collision binds to the exact in-file asset name.
        shape: Collision shape ("CONVEX"/"BOX"/"SPHERE"/"CAPSULE").
        index: Zero-based index among this render mesh's collisions (Unreal
            disambiguates multiples with a _NN suffix).
        scene_props: Scene properties containing collision settings
        original_name: The collision object's own authored name, kept (sanitised)
            when no engine convention is applied.

    Returns:
        The collision object's export name.

    Examples:
        >>> # None:   <original collision name>
        >>> # Unreal: UCX_MyMesh_00, UBX_MyMesh_01
        >>> # Godot:  MyMesh-convcolonly
        >>> # Custom: <prefix>MyMesh<suffix>
    """
    profile = resolve_collision_profile(scene_props)

    if profile == "NONE":
        # No convention - keep the collision's authored name as-is.
        return sanitise_filename(original_name)

    if profile == "UNREAL":
        # Map shape back to its Unreal prefix (default to convex UCX_).
        shape_prefix = next(
            (p for p, s in COLLISION_SHAPE_PREFIXES.items() if s == shape),
            "UCX_",
        )
        return f"{shape_prefix}{render_name}_{index:02d}"

    if profile == "GODOT":
        # Godot has no primitive shapes - everything is convex.
        suffix = (
            GODOT_COLLISION_SUFFIX_VISUAL
            if scene_props.mesh_export_collision_godot_visual
            else GODOT_COLLISION_SUFFIX_ONLY
        )
        return f"{render_name}{suffix}"

    # CUSTOM
    prefix = scene_props.mesh_export_collision_custom_prefix
    suffix = scene_props.mesh_export_collision_custom_suffix
    return f"{prefix}{render_name}{suffix}"


def copy_collision_for_export(
    collision_obj: Object,
    parent_obj: Object,
    render_name: str,
    shape: str,
    index: int,
    context: Context,
    scene_props,
    source_obj: Object = None,
) -> Object:
    """
    Create a copy of a collision mesh for export, named and parented for the
    target engine.

    The copy preserves the local transform relative to the parent (render mesh),
    mirroring copy_empty_for_export.

    Args:
        collision_obj: The collision mesh object to copy
        parent_obj: The export render object to parent the copy to
        render_name: The render mesh's export base name (for naming)
        shape: Collision shape ("CONVEX"/"BOX"/"SPHERE"/"CAPSULE")
        index: Zero-based index among this render mesh's collisions
        context: Blender context
        scene_props: Scene properties containing collision settings
        source_obj: The original object parent_obj was copied from

    Returns:
        The newly created collision mesh copy.
    """
    new_name = apply_collision_naming(
        render_name, shape, index, scene_props, collision_obj.name
    )

    # Copy object and its mesh data so the original is untouched.
    collision_copy = collision_obj.copy()
    collision_copy.data = collision_obj.data.copy()
    set_export_name(collision_copy, new_name)
    context.collection.objects.link(collision_copy)

    # matrix_world already includes the effect of constraints and animation,
    # so drop them from the copy or the exporter would apply them twice.
    collision_copy.constraints.clear()
    collision_copy.animation_data_clear()

    # Parent to the render object and preserve the offset from its source.
    attach_export_child(
        collision_copy, parent_obj, source_obj, collision_obj.matrix_world.copy()
    )

    return collision_copy


@contextlib.contextmanager
def safe_large_mesh_operation(obj, operation_name):
    """
    Context manager for operations on large meshes with memory management.

    Args:
        obj (bpy.types.Object): The mesh object.
        operation_name (str): Name of the operation.
    """
    poly_count = len(obj.data.polygons) if obj and obj.data else 0
    is_large = poly_count > LARGE_MESH_THRESHOLD

    if is_large:
        # Pre-operation cleanup
        MeshOperations.update_mesh_data(obj, with_memory_cleanup=True)

    try:
        yield
    finally:
        if is_large:
            # Post-operation cleanup
            MeshOperations.update_mesh_data(obj, with_memory_cleanup=True)


# --- Core Functions ---


@contextlib.contextmanager
def temp_selection_context(context, active_object=None, selected_objects=None):
    """
    Temporarily set the active object and selection using direct API.

    Args:
        context (bpy.context): The current Blender context.
        active_object (bpy.types.Object, optional):
            The object to set as active.
        selected_objects (list, optional): List of objects to select.

    Returns:
        None
    """
    # Store original state
    original_active = context.view_layer.objects.active
    original_selected = [obj for obj in context.scene.objects if obj.select_get()]

    try:
        # Deselect all objects directly
        for obj in context.scene.objects:
            if obj.select_get():
                obj.select_set(False)

        # Select requested objects directly
        if selected_objects:
            if not isinstance(selected_objects, list):
                selected_objects = [selected_objects]

            for obj in selected_objects:
                if obj and obj.name in context.scene.objects:
                    try:
                        obj.select_set(True)
                    except ReferenceError:
                        pass

        # Set active object directly
        if active_object and active_object.name in context.scene.objects:
            context.view_layer.objects.active = active_object
        elif selected_objects:
            for obj in selected_objects:
                if obj and obj.name in context.scene.objects:
                    context.view_layer.objects.active = obj
                    break

        yield

    finally:
        # Restore original state directly
        for obj in context.scene.objects:
            obj.select_set(False)

        for obj in original_selected:
            if obj and obj.name in context.scene.objects:
                try:
                    obj.select_set(True)
                except ReferenceError:
                    pass

        if original_active and original_active.name in context.scene.objects:
            try:
                context.view_layer.objects.active = original_active
            except ReferenceError:
                pass


def restore_selection(context, active_object, selected_objects):
    """Put the user's selection and active object back after an export."""
    for obj in list(context.selected_objects):
        obj.select_set(False)

    for obj in selected_objects:
        try:
            obj.select_set(True)
        except (ReferenceError, RuntimeError):
            pass

    try:
        context.view_layer.objects.active = active_object
    except (ReferenceError, RuntimeError):
        pass


def describe_error(error) -> str:
    """Return a one-line reason for an exception, for operator reports."""
    lines = [line.strip() for line in str(error).splitlines() if line.strip()]
    if not lines:
        return type(error).__name__
    # Operator errors carry a traceback; the last line holds the cause.
    reason = lines[-1]
    if reason.startswith("Error: "):
        reason = reason[len("Error: "):]
    return reason[:MAX_REASON_LENGTH]


def set_export_name(obj, name):
    """Record the name a temporary object must have in the exported file.

    Blender keeps names unique, so a copy cannot take a name the user's own
    object still holds: it becomes "Cube.001" instead. The wanted name is
    stored on the copy and applied by exact_export_names for the duration of
    the exporter call.

    Returns:
        str: The wanted name.
    """
    obj.name = name
    obj[EXPORT_NAME_PROP] = name
    return name


@contextlib.contextmanager
def exact_export_names(objects):
    """Give temporary export objects their exact names while exporting.

    Any local object or mesh that already holds a wanted name is renamed out
    of the way first and gets its name back on exit, so the user's scene is
    left as it was. Mesh data takes its object's name, since exporters write
    both.

    Args:
        objects: The objects about to be exported.
    """
    renamed = []  # (datablock, name before)
    displaced = []  # (user's datablock, its real name)
    recorded = []  # (object, wanted name)

    def claim(datablock, collection, name):
        if datablock.name == name:
            return
        holder = collection.get((name, None))
        if holder is not None:
            try:
                holder.name = f"{name}{DISPLACED_NAME_SUFFIX}"
            except (AttributeError, RuntimeError):
                return
            displaced.append((holder, name))
        name_before = datablock.name
        datablock.name = name
        renamed.append((datablock, name_before))

    try:
        for obj in dict.fromkeys(objects):
            if obj is None or EXPORT_NAME_PROP not in obj:
                continue
            name = obj[EXPORT_NAME_PROP]
            # Keep the bookkeeping property out of the exported file.
            del obj[EXPORT_NAME_PROP]
            recorded.append((obj, name))
            claim(obj, bpy.data.objects, name)
            if obj.type == "MESH" and obj.data:
                claim(obj.data, bpy.data.meshes, name)
        yield
    finally:
        for datablock, name_before in reversed(renamed):
            datablock.name = name_before
        for holder, name in reversed(displaced):
            holder.name = name
        for obj, name in recorded:
            obj[EXPORT_NAME_PROP] = name


def convert_curve_to_mesh_object(curve_obj, context):
    """
    Creates a new mesh object from a curve/metaball object and returns it.
    The original curve/metaball object is deleted.

    Args:
        curve_obj (bpy.types.Object): The curve/metaball object to convert.
        context (bpy.context): The current Blender context.

    Returns:
        bpy.types.Object: The new mesh object.
    """
    if not curve_obj or curve_obj.type not in ["CURVE", "META"]:
        return curve_obj


    try:
        # Store the original name and properties
        original_name = curve_obj.name
        original_location = curve_obj.location.copy()
        original_rotation = curve_obj.rotation_euler.copy()
        original_scale = curve_obj.scale.copy()

        # Get the dependency graph
        depsgraph = context.evaluated_depsgraph_get()

        # For metaballs, we need to ensure the view layer is updated
        if curve_obj.type == "META":
            # Debug metaball properties
            metaball = curve_obj.data
            if len(metaball.elements) > 0:
                for i, element in enumerate(metaball.elements):
                    pass

            # Force view layer update to ensure metaball is evaluated
            context.view_layer.update()
            # Update depsgraph
            depsgraph.update()

        # Get the evaluated object
        obj_eval = curve_obj.evaluated_get(depsgraph)

        # Create mesh from the evaluated object
        # For metaballs, we must use to_mesh() method
        if curve_obj.type == "META":
            # For metaballs, try getting mesh from the original object first
            # as duplicated metaballs might not evaluate properly
            original_eval = curve_obj.evaluated_get(depsgraph)
            mesh = None
            try:
                mesh = original_eval.to_mesh(
                    preserve_all_data_layers=True, depsgraph=depsgraph
                )

                # If still empty, the metaball might have evaluation issues
                if mesh and len(mesh.vertices) == 0:
                    # Try forcing a scene update and re-evaluation
                    bpy.context.view_layer.update()
                    depsgraph = context.evaluated_depsgraph_get()
                    original_eval.to_mesh_clear()  # Clear previous attempt
                    original_eval = curve_obj.evaluated_get(depsgraph)
                    mesh = original_eval.to_mesh(
                        preserve_all_data_layers=True, depsgraph=depsgraph
                    )

                # Verify mesh has geometry
                if mesh and len(mesh.vertices) == 0:
                    pass

                if mesh:
                    # For metaballs, we need to copy the evaluated mesh to main database
                    # Create a new mesh in main database and copy data
                    main_mesh = bpy.data.meshes.new(name=original_name)
                    main_mesh.from_pydata(
                        [v.co for v in mesh.vertices],
                        mesh.edges,
                        [p.vertices for p in mesh.polygons],
                    )
                    main_mesh.update()
                    mesh = main_mesh
                else:
                    raise RuntimeError(f"Failed to create mesh from {curve_obj.type}")
            finally:
                # Always clean up the evaluated mesh
                original_eval.to_mesh_clear()
        else:
            mesh = bpy.data.meshes.new_from_object(obj_eval)
            # Verify mesh has geometry
            if mesh and len(mesh.vertices) == 0:
                pass

        if mesh:
            # Create a new mesh object
            mesh_obj = bpy.data.objects.new(name=original_name, object_data=mesh)

            # Copy transforms
            mesh_obj.location = original_location
            mesh_obj.rotation_euler = original_rotation
            mesh_obj.scale = original_scale

            # Copy other important properties
            mesh_obj.parent = curve_obj.parent
            mesh_obj.matrix_world = curve_obj.matrix_world.copy()

            # Link to the same collections
            for collection in curve_obj.users_collection:
                collection.objects.link(mesh_obj)

            # Remove the curve object
            bpy.data.objects.remove(curve_obj, do_unlink=True)

            return mesh_obj
        else:
            raise RuntimeError(f"Failed to create mesh from {curve_obj.type}")

    except Exception as e:
        raise RuntimeError(f"Failed to convert {curve_obj.type} to mesh: {e}") from e


def create_lod_hierarchy(base_obj, lod_objects, group_name, context):
    """
    Creates a parent/child hierarchy for LODs suitable for game engines.

    The parent empty is tagged with the ``fbx_type = "LodGroup"`` custom
    property. Blender's binary FBX exporter reads this and writes the empty as
    an FBX ``LodGroup`` node (rather than a plain ``Null``), which Unreal Engine
    recognises so the LODs import as a single Static Mesh with LOD0..LODn
    instead of separate meshes (issue #12).

    Args:
        base_obj (bpy.types.Object): The base LOD0 object.
        lod_objects (list): List of LOD objects (LOD1, LOD2, etc.).
        group_name (str): Name for the LodGroup node. This becomes the imported
            asset name in the engine, so pass the prefixed/converted base name
            (e.g. "SM_MyMesh") without a "_LODGroup" suffix.
        context (bpy.context): The current Blender context.

    Returns:
        bpy.types.Object: The parent empty object with LODs as children.
    """
    # Create an empty parent object. Name it cleanly (no "_LODGroup" suffix) so
    # the engine names the imported asset after group_name directly.
    parent_empty = bpy.data.objects.new(name=group_name, object_data=None)
    set_export_name(parent_empty, group_name)
    parent_empty.empty_display_type = "PLAIN_AXES"
    parent_empty.empty_display_size = 1.0

    # Tag as an FBX LodGroup so Unreal imports the children as a single mesh's
    # LODs. Only honoured by Blender's binary FBX exporter (the one used here).
    parent_empty["fbx_type"] = "LodGroup"

    # Link to scene
    context.collection.objects.link(parent_empty)

    # Set parent for base object and LODs
    base_obj.parent = parent_empty
    set_export_name(base_obj, f"{group_name}_LOD0")

    for i, lod_obj in enumerate(lod_objects, start=1):
        lod_obj.parent = parent_empty
        set_export_name(lod_obj, f"{group_name}_LOD{i}")

    return parent_empty


def merge_collection_objects(collection, context):
    """
    Merges all mesh objects in a collection into a single mesh.

    Args:
        collection (bpy.types.Collection): The collection to merge.
        context (bpy.context): The current Blender context.

    Returns:
        bpy.types.Object: The merged mesh object.

    Raises:
        ValidationError: If collection is empty or has no meshes
        ProcessingError: If merging fails
    """
    # Get all mesh objects in the collection (including converted curves/metaballs)
    mesh_objects = []
    temp_objects = []  # Track temporary objects for cleanup
    skipped_objects = []  # Track objects that were skipped

    for obj in collection.objects:
        if obj.type == "MESH":
            # Log geometry nodes that could output instances
            for mod in obj.modifiers:
                if mod.type == "NODES" and mod.show_viewport:
                    pass
            mesh_objects.append(obj)
        elif obj.type == "CURVE":
            # Convert curve to mesh first
            try:
                converted = convert_curve_to_mesh_object(obj.copy(), context)
                mesh_objects.append(converted)
                temp_objects.append(converted)
            except Exception as e:
                skipped_objects.append((obj.name, "curve conversion failed"))
                continue
        elif obj.type == "META":
            # Convert metaball to mesh first
            try:
                copy_obj, temp_meta = create_export_copy(obj, context)
                mesh_objects.append(copy_obj)
                if temp_meta:
                    temp_objects.append(temp_meta)
                temp_objects.append(copy_obj)
            except Exception as e:
                skipped_objects.append((obj.name, "metaball conversion failed"))
                continue
        elif obj.type == "EMPTY" and obj.instance_type == "COLLECTION":
            # Handle collection instances (often from geometry nodes)
            skipped_objects.append((obj.name, "collection instance not supported"))
        else:
            # Unsupported object type
            skipped_objects.append((obj.name, f"unsupported type {obj.type}"))

    # Log summary of skipped objects if any
    if skipped_objects:
        skipped_summary = ", ".join(
            [f"'{name}' ({reason})" for name, reason in skipped_objects]
        )

    if not mesh_objects:
        if skipped_objects:
            raise ValidationError(
                f"Collection '{collection.name}' contains no valid mesh objects. "
                f"Skipped {len(skipped_objects)} unsupported object(s)."
            )
        raise ValidationError(
            f"Collection '{collection.name}' contains no valid mesh objects"
        )

    try:
        # Create a new bmesh object
        bm = bmesh.new()

        # Track material remapping
        merged_materials = []

        for obj in mesh_objects:
            # Get the evaluated mesh with modifiers applied (including geometry nodes)
            depsgraph = context.evaluated_depsgraph_get()
            obj_eval = obj.evaluated_get(depsgraph)

            # Use preserve_all_data_layers to keep custom attributes from geo nodes
            try:
                mesh = obj_eval.to_mesh(
                    preserve_all_data_layers=True, depsgraph=depsgraph
                )

                # Check if this object has geometry nodes and log it
                has_geo_nodes = any(
                    m.type == "NODES" for m in obj.modifiers if m.show_viewport
                )
                if has_geo_nodes:
                    pass

                # Create a transformation matrix
                transform_matrix = obj.matrix_world

                # Add materials and create mapping
                material_offset = len(merged_materials)
                for mat in obj.data.materials:
                    if mat:
                        merged_materials.append(mat)

                # Create temporary bmesh for this object
                temp_bm = bmesh.new()
                try:
                    temp_bm.from_mesh(mesh)

                    # Apply transformation
                    temp_bm.transform(transform_matrix)

                    # Remap material indices
                    for face in temp_bm.faces:
                        face.material_index += material_offset

                    # Merge into main bmesh
                    temp_mesh = bpy.data.meshes.new(name="temp")
                    temp_bm.to_mesh(temp_mesh)
                    bm.from_mesh(temp_mesh)
                    bpy.data.meshes.remove(temp_mesh)
                finally:
                    temp_bm.free()
            finally:
                # Always clean up evaluated mesh
                obj_eval.to_mesh_clear()

        # Remove duplicate vertices
        bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=0.0001)

        # Create the final mesh
        merged_mesh = bpy.data.meshes.new(name=f"{collection.name}_merged")
        bm.to_mesh(merged_mesh)
        bm.free()

        # Create the merged object
        merged_obj = bpy.data.objects.new(
            name=f"{collection.name}_LOD0", object_data=merged_mesh
        )

        # Assign materials
        for mat in merged_materials:
            merged_obj.data.materials.append(mat)

        # Link to scene
        context.collection.objects.link(merged_obj)

        # Clean up temporary objects
        for temp_obj in temp_objects:
            bpy.data.objects.remove(temp_obj, do_unlink=True)

        return merged_obj

    except Exception as e:
        # Clean up on failure
        for temp_obj in temp_objects:
            try:
                bpy.data.objects.remove(temp_obj, do_unlink=True)
            except (ReferenceError, RuntimeError):
                pass
        raise ProcessingError(f"Failed to merge collection: {e}") from e


def create_export_copy(original_obj, context):
    """
    Creates a linked copy of the object and its data without mode switching.

    Args:
        original_obj (bpy.types.Object): The original object to copy.
        context (bpy.context): The current Blender context.

    Returns:
        tuple: (copied_object, temp_metaball_mesh_to_cleanup or None)

    Raises:
        ValidationError: If object type is invalid
        ProcessingError: If copying fails
    """
    if not original_obj:
        raise ValidationError("Cannot copy None object")

    if original_obj.type not in ["MESH", "CURVE", "META"]:
        raise ValidationError(f"Invalid object type '{original_obj.type}' for copying")

    temp_metaball_mesh = None

    # For metaballs, convert to mesh first, then duplicate the mesh
    if original_obj.type == "META":
        depsgraph = context.evaluated_depsgraph_get()
        obj_eval = original_obj.evaluated_get(depsgraph)
        mesh = None
        try:
            mesh = obj_eval.to_mesh(preserve_all_data_layers=True, depsgraph=depsgraph)

            if mesh and len(mesh.vertices) > 0:
                # Create a new mesh object with the converted mesh
                new_mesh = bpy.data.meshes.new(name=f"{original_obj.name}_mesh")
                new_mesh.from_pydata(
                    [v.co for v in mesh.vertices],
                    [e.vertices for e in mesh.edges],
                    [p.vertices for p in mesh.polygons],
                )
                new_mesh.update()

                mesh_obj = bpy.data.objects.new(
                    name=f"{original_obj.name}_converted", object_data=new_mesh
                )
                mesh_obj.location = original_obj.location
                mesh_obj.rotation_euler = original_obj.rotation_euler
                mesh_obj.scale = original_obj.scale
                mesh_obj.matrix_world = original_obj.matrix_world.copy()

                # Transfer materials from original metaball to mesh
                if original_obj.data.materials:
                    for mat in original_obj.data.materials:
                        if mat:
                            mesh_obj.data.materials.append(mat)

                # Link to scene temporarily for duplication
                context.collection.objects.link(mesh_obj)

                # Apply smooth shading to metaball mesh
                # (metaballs are inherently smooth)
                # Use modern Blender 4.1+ API for smooth shading
                try:
                    # Apply basic smooth shading
                    for poly in mesh_obj.data.polygons:
                        poly.use_smooth = True

                    # For Blender 4.1+, use "Smooth by Angle" modifier
                    # instead of deprecated operator
                    # Check if we can add the modifier (Blender 4.1+)
                    if hasattr(bpy.types, "NodesModifier"):
                        # Try to add smooth by angle modifier
                        smooth_mod = mesh_obj.modifiers.new(
                            name="Smooth by Angle", type="NODES"
                        )
                        # Note: In production, you'd set up the geometry nodes tree here
                        # For now, basic smooth shading is sufficient for metaballs
                        mesh_obj.modifiers.remove(smooth_mod)

                except (AttributeError, RuntimeError):
                    pass

                # Store the temporary mesh object for cleanup later
                temp_metaball_mesh = mesh_obj
                # Now continue with normal duplication of the mesh object
                original_obj = mesh_obj
            else:
                raise ProcessingError("Metaball conversion resulted in empty mesh")

        except Exception as e:
            raise ProcessingError(f"Metaball to mesh conversion failed: {e}") from e
        finally:
            # Always clean up the evaluated mesh
            obj_eval.to_mesh_clear()


    # Use the context manager to handle selection and active object
    with temp_selection_context(
        context, active_object=original_obj, selected_objects=[original_obj]
    ):
        try:
            # Duplicate the active object (linked)
            # more direct and conventional way to perform a non-interactive
            # linked duplication than bpy.ops.object.duplicate(linked=True)
            success, result = MeshOperations.safe_operator_call(
                bpy.ops.object.duplicate_move_linked,
                f"Failed to duplicate object '{original_obj.name}'",
                OBJECT_OT_duplicate={"linked": True, "mode": "TRANSLATION"},
                TRANSFORM_OT_translate={"value": (0, 0, 0)},  # No actual move
            )

            if not success:
                raise ProcessingError(
                    f"Operator duplicate_move_linked failed for '{original_obj.name}'"
                )

            # The new duplicate becomes the active object
            # after the operator runs
            copy_obj = context.view_layer.objects.active
            if not copy_obj:
                raise ProcessingError(
                    f"No active object after duplication of '{original_obj.name}'"
                )


            # Make data single user FIRST for curves/metaballs to ensure
            # we don't affect the original
            if copy_obj and copy_obj.type in ["CURVE", "META"]:
                if copy_obj.data and copy_obj.data.users > 1:
                    copy_obj.data = copy_obj.data.copy()
                # Now convert to mesh - this returns a new object
                copy_obj = convert_curve_to_mesh_object(copy_obj, context)

            # Make Mesh Data Single User (for regular meshes or after conversion)
            if copy_obj and copy_obj.data and copy_obj.data.users > 1:
                copy_obj.data = copy_obj.data.copy()

                # Optimise memory for large meshes after making single user
                optimise_for_large_mesh(copy_obj)

            return copy_obj, temp_metaball_mesh

        except Exception as e:
            # Attempt cleanup if copy_obj was created but failed later
            copy_obj_ref = None
            try:
                copy_obj_ref = context.view_layer.objects.active
                if copy_obj_ref and copy_obj_ref != original_obj:
                    bpy.data.objects.remove(copy_obj_ref, do_unlink=True)
            except (ReferenceError, RuntimeError):
                pass

            raise RuntimeError(
                f"Failed to create operator copy of {original_obj.name}: {e}"
            ) from e


def sanitise_filename(name: str) -> str:
    """
    Remove characters that are problematic in filenames.

    Args:
        name: The name to sanitise

    Returns:
        The sanitised name

    Examples:
        >>> sanitise_filename("my/file*name.txt")
        'my_file_name_txt'
        >>> sanitise_filename("object:2")
        'object_2'
    """
    # Character class [\\/:*?"<>|.] matches all filesystem-illegal characters:
    # \ (backslash), / (forward slash), : (colon), * (asterisk),
    # ? (question mark), " (quote), < (less-than), > (greater-than),
    # | (pipe), . (period)
    # All are replaced with underscore for cross-platform compatibility
    sanitised = re.sub(r'[\\/:*?"<>|.]', "_", name)
    return sanitised


def apply_naming_convention(name: str, convention: str) -> str:
    """
    Apply specific naming convention to a filename.

    Args:
        name: The name to convert
        convention: The convention to apply ("DEFAULT", "GODOT", "UNITY", "UNREAL")

    Returns:
        The converted name

    Examples:
        >>> apply_naming_convention("MyMeshObject", "GODOT")
        'my_mesh_object'
        >>> apply_naming_convention("my mesh object", "UNITY")
        'My_Mesh_Object'
        >>> apply_naming_convention("SM_my_mesh", "UNREAL")
        'SM_MyMesh'
    """
    if convention == "DEFAULT":
        # For default, just sanitise normally
        return sanitise_filename(name)

    elif convention == "UNREAL":
        # Unreal Engine: PascalCase, no spaces, remove illegal chars
        try:
            # Replace illegal characters with spaces for splitting
            # Don't treat dots as separators - they could be version
            # numbers (e.g., "object.2")
            # This includes: \ / : * ? " < > | -
            temp_name = re.sub(r'[\\/:*?"<>|\-]', " ", name)

            # Convert dots that are likely separators (surrounded by letters) to spaces
            # but preserve dots that are likely version numbers (followed by digits)
            # Negative lookahead (?![0-9]) ensures we don't match dots before digits
            temp_name = re.sub(r"\.(?![0-9])", " ", temp_name)

            # Handle underscores: check if this looks like a known Unreal prefix
            prefix = ""
            if (
                "_" in temp_name and len(temp_name) > 4
            ):  # Make sure string is long enough
                parts = temp_name.split("_", 1)
                if len(parts) > 0 and parts[0].upper() in UNREAL_KNOWN_PREFIXES:
                    prefix = parts[0].upper() + "_"
                    temp_name = parts[1] if len(parts) > 1 else ""

            # Split on spaces and underscores for PascalCase conversion
            temp_name = temp_name.replace("_", " ")
            words = [w for w in temp_name.split() if w]

            # Convert each word to PascalCase, handling dots within words
            pascal_parts = []
            for word in words:
                if "." in word:
                    # Handle version numbers like "cube.2" -> "Cube2"
                    parts = word.split(".")
                    converted_parts = []
                    for part in parts:
                        if part.isdigit():
                            converted_parts.append(part)  # Keep numbers as-is
                        else:
                            converted_parts.append(part.capitalize())
                    pascal_parts.append("".join(converted_parts))
                else:
                    pascal_parts.append(word.capitalize())

            pascal_case = "".join(pascal_parts)

            # Make sure we return a valid name
            result = prefix + pascal_case
            if not result:  # Fallback if something went wrong
                result = "Unnamed"

            return result

        except (AttributeError, TypeError, ValueError):
            # Fallback to standard sanitisation on any error
            return sanitise_filename(name)

    elif convention == "UNITY":
        # Unity: Capitalised_Words_With_Underscores (e.g. "TestCube" -> "Test_Cube")
        try:
            # Replace illegal chars and existing separators with spaces so that
            # both delimited and camelCase names split into discrete words.
            temp_name = re.sub(r'[\\/:*?"<>|.\-]', " ", name)
            temp_name = temp_name.replace("_", " ")

            # Split into words, including on case changes (same pattern as GODOT)
            # so "TestCube" -> ["Test", "Cube"] and "my mesh" -> ["my", "mesh"].
            words = re.findall(
                r"[A-Z]*[a-z]+|[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]|[0-9]+", temp_name
            )

            # Capitalise each word and join with underscores.
            words = [word.capitalize() for word in words if word and word.strip()]
            result = "_".join(words)

            return result if result else sanitise_filename(name)
        except (AttributeError, TypeError, ValueError):
            return sanitise_filename(name)

    elif convention == "GODOT":
        # Godot: snake_case naming (all lowercase with underscores)
        try:
            # First sanitise illegal chars and replace with spaces for processing
            # Character class [\\/:*?"<>|.\-] matches all filesystem-unsafe chars
            temp_name = re.sub(r'[\\/:*?"<>|.\-]', " ", name)
            temp_name = temp_name.replace(
                "_", " "
            )  # Convert existing underscores to spaces

            # Split into words (handles both spaces and case changes)
            # Complex regex pattern breaks down as follows:
            #   [A-Z]*[a-z]+        - Matches camelCase words
            #                         (e.g., "camel" in "camelCase")
            #   [A-Z]+(?=[A-Z][a-z]|\b) - Matches acronyms (e.g., "FBX" in "FBXLoader")
            #   [A-Z]               - Matches single uppercase letters
            #   [0-9]+              - Matches numeric sequences
            #                         (e.g., "123" in "mesh123")
            # Example: "FBXLoaderV2" -> ["FBX", "Loader", "V", "2"]
            words = re.findall(
                r"[A-Z]*[a-z]+|[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]|[0-9]+", temp_name
            )

            # Convert all words to lowercase and join with underscores
            words = [word.lower() for word in words if word and word.strip()]
            result = "_".join(words)

            # Clean up multiple underscores and remove leading/trailing ones
            # Pattern r'_+' matches one or more consecutive underscores
            result = re.sub(r"_+", "_", result).strip("_")

            return (
                result if result else sanitise_filename(name).lower().replace(" ", "_")
            )

        except (AttributeError, TypeError, ValueError):
            # Fallback: basic conversion to snake_case
            temp_name = sanitise_filename(name).lower().replace(" ", "_")
            return re.sub(r"_+", "_", temp_name).strip("_")

    return sanitise_filename(name)  # Fallback to standard sanitisation


def detect_batch_default_name(objects: List[Object]) -> str:
    """Detect the default filename for a combined batch export.

    Prefers a real (user-created) collection shared by every object, ignoring
    the scene's master collection since it isn't a meaningful asset grouping.
    Falls back to the first object's name when there's no shared collection.

    Args:
        objects: List of objects being exported.

    Returns:
        The detected default name (shared collection name or first object name).
    """
    if not objects:
        return "batch_export"

    # Find a collection common to every object.
    common = set(objects[0].users_collection)
    for obj in objects[1:]:
        common.intersection_update(obj.users_collection)
        if not common:
            break

    # Master scene collections aren't asset groupings - exclude them so that
    # objects merely sharing the scene root fall back to the object name.
    master_collections = {scene.collection for scene in bpy.data.scenes}
    common -= master_collections

    if common:
        return next(iter(common)).name
    return objects[0].name


def get_batch_export_filename(
    objects: List[Object], scene_props, override_name: Optional[str] = None
) -> str:
    """
    Determine the filename for batch glTF export based on collection membership.

    Uses the collection name if all objects belong to the same collection,
    otherwise uses the first object's name as fallback. Applies naming convention,
    prefix, and suffix according to scene properties.

    Args:
        objects: List of objects being exported
        scene_props: Scene export properties containing naming settings
        override_name: Optional user-specified name from dialog (takes precedence)

    Returns:
        Base filename (without extension) for the batch export

    Examples:
        >>> # Objects from "Trees" collection
        >>> get_batch_export_filename([oak, pine, birch], scene_props)
        'trees'  # With Godot convention

        >>> # Objects from different collections
        >>> get_batch_export_filename([rock1, tree1], scene_props)
        'rock1'  # Uses first object's name

        >>> # User-specified name
        >>> get_batch_export_filename([oak, pine], scene_props, override_name="forest")
        'forest'  # Uses override name
    """
    # Use override name if provided
    if override_name:
        base_name = override_name
    else:
        base_name = detect_batch_default_name(objects)

    # Apply prefix and suffix (gated by the naming-enabled toggle)
    prefix, suffix, convention = resolve_naming(scene_props)

    if prefix:
        base_name = f"{prefix}{base_name}"
    if suffix:
        base_name = f"{base_name}{suffix}"

    # Apply naming convention
    final_name = apply_naming_convention(base_name, convention)

    # Ensure name doesn't exceed maximum length
    if len(final_name) > MAX_FILENAME_LENGTH:
        truncated = final_name[: MAX_FILENAME_LENGTH - len(FILENAME_TRUNCATE_SUFFIX)]
        final_name = truncated + FILENAME_TRUNCATE_SUFFIX

    return final_name


def batch_export_preview_filename(
    objects: List[Object], scene_props, batch_name: str
) -> str:
    """Return the exact filename a combined glTF batch export will write.

    Uses get_batch_export_filename, so the dialog preview cannot drift from
    the real naming order, and the extension for the chosen glTF type.
    """
    base_name = get_batch_export_filename(
        objects, scene_props, override_name=batch_name.strip()
    )
    ext = ".glb" if scene_props.mesh_export_gltf_type == "GLB" else ".gltf"
    return f"{base_name}{ext}"


def resolve_export_base_name(original_name: str, scene_props) -> str:
    """Return the export base name (and filename stem) for a source object.

    Strips a trailing LOD suffix, then applies the naming convention, prefix
    and suffix, and truncates over-long names.

    Args:
        original_name: The source object's name
        scene_props: Scene properties containing naming settings

    Returns:
        The base name, without any LOD suffix or file extension
    """
    # Remove an existing LOD suffix (e.g. "Rock_LOD1"), but only a real one
    # at the end of the name: "Castle_LODGE" is left alone.
    original_name = LOD_SUFFIX_PATTERN.sub("", original_name) or original_name

    # Resolve naming settings (gated by the naming-enabled toggle)
    prefix, suffix, convention = resolve_naming(scene_props)

    # Apply naming convention (this handles sanitisation internally)
    base_name = prefix + apply_naming_convention(original_name, convention) + suffix

    # Truncate if name too long to avoid filesystem issues
    if len(base_name) > MAX_FILENAME_LENGTH:
        suffix_len = len(FILENAME_TRUNCATE_SUFFIX)
        base_name = (
            base_name[: MAX_FILENAME_LENGTH - suffix_len] + FILENAME_TRUNCATE_SUFFIX
        )

    return base_name


def setup_export_object(
    obj,
    original_obj_name,
    scene_props,
    lod_level=None,
    skip_zero_location=False,
):
    """
    Renames object, applies prefix/suffix/LOD naming, zeros location.

    The object is unparented (keeping its world transform) and its full world
    3x3 matrix (rotation, scale, shear and delta transforms) is baked into the
    mesh, so afterwards its local axes match the world axes. Constraints and
    animation are removed from the object once baked. Callers apply modifiers
    before this, so they evaluate in the object's own local space as in the
    viewport. For FBX, the axis conversion and export scale are applied
    later, by export_object, so decimation still runs in Blender's own space.

    Args:
        obj (bpy.types.Object): The object to set up for export.
        original_obj_name (str): The original name of the object.
        scene_props (bpy.types.PropertyGroup): Scene properties for export.
        lod_level (int, optional): LOD level for naming. Defaults to None.
        skip_zero_location (bool): Skip zero location even if enabled in settings.
            Used for batch exports to preserve spatial relationships. Defaults to False.

    Returns:
        tuple: The final name, base name, and export scale of the object.
    """
    if not obj:
        return None, None, 1.0
    try:
        base_name = resolve_export_base_name(original_obj_name, scene_props)

        final_name = (
            f"{base_name}_LOD{lod_level:02d}" if lod_level is not None else base_name
        )
        set_export_name(obj, final_name)

        # Detach from any parent and bake the world rotation, scale and shear
        # into the mesh, so the object's axes line up with the world. The
        # parent is not exported; leaving it parented would apply its
        # transform a second time on export. Location is handled below.
        bake_object_transform(obj)

        # Zero location if specified in scene properties
        # Skip for batch exports to preserve spatial relationships
        if scene_props.mesh_export_zero_location and not skip_zero_location:
            obj.location = (0.0, 0.0, 0.0)

        # Calculate final scale factor but DON'T apply it to mesh data
        # This avoids memory-intensive vertex transformations
        final_scale_factor = scene_props.mesh_export_scale
        if scene_props.mesh_export_units == "CENTIMETERS":
            # Apply conversion factor for Metres (Blender default) to Centimetres
            final_scale_factor *= METERS_TO_CENTIMETERS

        # For GLTF and USD, apply scale to object transform instead of
        # passing to exporter. This avoids potential exporter parameter
        # issues whilst maintaining zero performance cost. The location is
        # scaled too, so objects keep their spacing in a combined export.
        if scene_props.mesh_export_format in ["GLTF", "USD"]:
            if abs(final_scale_factor - 1.0) > 1e-6:
                # Set object-level scale (zero-cost, no mesh vertex transformation)
                obj.scale = (final_scale_factor, final_scale_factor, final_scale_factor)
                obj.location = obj.location * final_scale_factor
                final_scale_factor = (
                    1.0  # Don't pass to exporter, already applied to object
                )

        return final_name, base_name, final_scale_factor
    except Exception as e:
        raise RuntimeError(f"Failed to setup (rename/zero) {obj.name}: {e}") from e


def rename_lod_object(obj, base_name, lod_level):
    """Rename an LOD copy for its level without touching its transforms.

    LOD1 and later are made from an LOD0 object that setup_export_object has
    already unparented, rotated and scaled. Running setup_export_object again
    would apply the export scale a second time (and, while the object's
    matrix_world is stale, the rotation too), so only the name changes here.

    Returns:
        str: The object's export name for this level.
    """
    return set_export_name(obj, f"{base_name}_LOD{lod_level:02d}")


def _flipped_corner_sources(mesh):
    """Return, for each corner after ``Mesh.flip_normals``, the index of the
    corner it was before the flip.

    The flip keeps each face's first corner and reverses the rest, so corner
    ``j`` of a face with ``n`` corners came from corner ``(n - j) % n``. This
    holds even when a face uses the same vertex more than once.
    """
    face_count = len(mesh.polygons)
    loop_starts = np.empty(face_count, dtype=np.int64)
    mesh.polygons.foreach_get("loop_start", loop_starts)
    loop_totals = np.empty(face_count, dtype=np.int64)
    mesh.polygons.foreach_get("loop_total", loop_totals)
    starts = np.repeat(loop_starts, loop_totals)
    totals = np.repeat(loop_totals, loop_totals)
    offsets = np.arange(len(mesh.loops), dtype=np.int64) - starts
    return starts + (totals - offsets) % totals


def _read_corner_normals(mesh):
    """Return the mesh's corner normals as an (n, 3) float32 array."""
    normals = np.empty(len(mesh.loops) * 3, dtype=np.float32)
    mesh.corner_normals.foreach_get("vector", normals)
    return normals.reshape(-1, 3)


def transform_mesh_data(mesh, matrix, custom_normals=None):
    """Transform a mesh's vertices, shape keys and custom normals by ``matrix``.

    ``Mesh.transform`` leaves the face winding alone, so a mirroring matrix
    (negative determinant) would turn the mesh inside out. In that case the
    faces are flipped as well, as Blender's own Apply Transform does.

    ``Mesh.flip_normals`` does not handle custom normals, and non-uniform
    scale distorts them, so custom normals are read before the transform,
    transformed by the inverse transpose and written back to the same
    corners afterwards.

    Args:
        mesh (bpy.types.Mesh): The mesh to transform.
        matrix (mathutils.Matrix): 4x4 transform matrix.
        custom_normals (numpy.ndarray): Optional (n, 3) corner normals to
            write after the transform instead of transforming the current
            ones, in the corner order the mesh has after the transform. Used
            to restore saved normals exactly when undoing a transform.
    """
    mat3 = matrix.to_3x3()
    flip = mat3.determinant() < 0.0

    if custom_normals is not None:
        mesh.transform(matrix, shape_keys=True)
        if flip:
            mesh.flip_normals()
        mesh.normals_split_custom_set(custom_normals)
        mesh.update()
        return

    if mesh.has_custom_normals and len(mesh.loops) > 0:
        custom_normals = _read_corner_normals(mesh)
        normal_matrix = np.array(mat3.inverted_safe().transposed(), dtype=np.float32)
        custom_normals = custom_normals @ normal_matrix.T
        lengths = np.linalg.norm(custom_normals, axis=1, keepdims=True)
        custom_normals /= np.maximum(lengths, 1e-12)

    mesh.transform(matrix, shape_keys=True)
    if flip:
        mesh.flip_normals()

    if custom_normals is not None:
        if flip:
            # Put each normal back on the corner it came from: the flip
            # reorders corners within each face.
            custom_normals = custom_normals[_flipped_corner_sources(mesh)]
        mesh.normals_split_custom_set(custom_normals)

    mesh.update()


def bake_object_transform(obj):
    """Unparent an object and bake its world rotation, scale and shear into
    its mesh.

    Afterwards the object keeps only its world location: it has no parent,
    and its rotation (in every rotation mode), scale and delta transforms are
    reset. The full world 3x3 matrix is applied to the mesh rather than
    decomposed into location, rotation and scale, so shear from a rotated
    child under a non-uniformly scaled parent is kept.

    The baked matrix includes constraints and the current frame's animation.
    Both are then removed from the object, so the exporter cannot apply them
    a second time on top of the baked mesh.

    Objects that are not meshes cannot hold a baked transform; they are only
    unparented, keeping their world transform.

    Args:
        obj (bpy.types.Object): The object to bake.

    Raises:
        RuntimeError: If the transform cannot be applied.
    """
    if not obj:
        return

    try:
        # matrix_basis includes the delta transforms; matrix_world adds the
        # parent's and the constraints', but is only needed (and only
        # trusted) when the object is parented or constrained.
        world = (
            obj.matrix_world.copy()
            if obj.parent is not None or len(obj.constraints) > 0
            else obj.matrix_basis.copy()
        )

        obj.parent = None
        obj.matrix_parent_inverse = Matrix.Identity(4)

        # The world matrix above already holds the constraints' effect and
        # the animated transform at the current frame. Left on the copy,
        # the exporter would evaluate them again (FBX bakes animation by
        # default) on top of the baked mesh.
        obj.constraints.clear()
        obj.animation_data_clear()

        # Reset every transform channel, including the ones matrix_basis
        # reads but the current rotation mode does not show, so none of them
        # is applied a second time on export.
        obj.delta_location = (0.0, 0.0, 0.0)
        obj.delta_rotation_euler = (0.0, 0.0, 0.0)
        obj.delta_rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
        obj.delta_scale = (1.0, 1.0, 1.0)
        obj.rotation_euler = (0.0, 0.0, 0.0)
        obj.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
        obj.rotation_axis_angle = (0.0, 0.0, 1.0, 0.0)
        obj.scale = (1.0, 1.0, 1.0)

        if obj.type == "MESH" and obj.data:
            transform_mesh_data(obj.data, world.to_3x3().to_4x4())
            obj.location = world.translation
        else:
            obj.matrix_basis = world
    except (AttributeError, RuntimeError, TypeError, ValueError) as e:
        raise RuntimeError(f"Transform application failed for {obj.name}") from e


def resolve_fbx_axes(axis_forward, axis_up):
    """Resolve a forward/up pair to the one the FBX exporter would use.

    If forward and up land on the same axis (a degenerate combo the FBX export
    operator silently auto-corrects via orientation_helper), apply Blender's
    own resolution rule (bump the up axis to the next one), as
    bpy_extras.axis_conversion_ensure does.

    Returns:
        tuple: (axis_forward, axis_up).
    """
    if axis_forward[-1] == axis_up[-1]:
        axis_up = axis_up[:-1] + "XYZ"[("XYZ".index(axis_up[-1]) + 1) % 3]
    return axis_forward, axis_up


def get_fbx_export_space_matrix(axis_forward, axis_up, export_scale):
    """Build the matrix that converts Blender space to the chosen FBX space.

    Combines the axis conversion (from Blender's Y forward, Z up) with the
    uniform export scale.

    Args:
        axis_forward (str): Target FBX forward axis
            (e.g. ``mesh_export_coord_forward``).
        axis_up (str): Target FBX up axis (e.g. ``mesh_export_coord_up``).
        export_scale (float): Uniform export scale factor.

    Returns:
        mathutils.Matrix: 4x4 conversion matrix.
    """
    # Resolve a degenerate pair first so axis_conversion doesn't raise
    axis_forward, axis_up = resolve_fbx_axes(axis_forward, axis_up)

    m_axis = axis_conversion(
        from_forward="Y",
        from_up="Z",
        to_forward=axis_forward,
        to_up=axis_up,
    ).to_4x4()
    return m_axis @ Matrix.Scale(export_scale, 4)


@contextlib.contextmanager
def baked_fbx_export_space(objects, axis_forward, axis_up, export_scale):
    """Temporarily convert a set of objects into FBX export space.

    Blender's built-in FBX exporter, when run with ``bake_space_transform=True``,
    bakes the global matrix (axis conversion + scale) into every vertex and normal
    using a slow per-vertex Python loop (Blender T39251/T95408). For dense meshes
    this dominates export time. This does the same conversion with the fast
    C-level ``mesh.transform()``, so the exporter can run with neutral settings.

    The whole exported hierarchy is converted together: every mesh gets the
    matrix M baked into its data, and every object's local transform T becomes
    M @ T @ M^-1. That maps each point p to M @ p, so children (collision
    meshes, attachment and slot empties) and object locations stay in step
    with the geometry. Everything is restored on exit, so the same object can
    be exported again (for example at the next LOD level).

    Args:
        objects: The objects being exported (parents and their children).
        axis_forward (str): Target FBX forward axis.
        axis_up (str): Target FBX up axis.
        export_scale (float): Uniform export scale factor.
    """
    m_bake = get_fbx_export_space_matrix(axis_forward, axis_up, export_scale)
    m_bake_inv = m_bake.inverted()

    objects = [o for o in dict.fromkeys(objects) if o is not None]
    saved = [
        (o, o.matrix_parent_inverse.copy(), o.matrix_basis.copy()) for o in objects
    ]
    # Bake each mesh datablock once, even if objects share it
    meshes = list(
        {o.data.as_pointer(): o.data for o in objects if o.type == "MESH" and o.data}
        .values()
    )

    # (mesh, original custom normals or None) for each mesh baked so far.
    # Restoring the saved normals, rather than transforming the baked ones
    # back, stops repeated exports (one per LOD) drifting them.
    baked_meshes = []
    try:
        for obj, parent_inverse, basis in saved:
            local = parent_inverse @ basis
            obj.matrix_parent_inverse = Matrix.Identity(4)
            obj.matrix_basis = m_bake @ local @ m_bake_inv
        for mesh in meshes:
            original_normals = (
                _read_corner_normals(mesh)
                if mesh.has_custom_normals and len(mesh.loops) > 0
                else None
            )
            transform_mesh_data(mesh, m_bake)
            baked_meshes.append((mesh, original_normals))
        yield
    finally:
        for mesh, original_normals in baked_meshes:
            transform_mesh_data(mesh, m_bake_inv, custom_normals=original_normals)
        for obj, parent_inverse, basis in saved:
            obj.matrix_parent_inverse = parent_inverse
            obj.matrix_basis = basis


def apply_mesh_modifiers(obj, modifier_mode="VISIBLE"):
    """
    Apply modifiers on a mesh object based on the specified mode.

    Args:
        obj (bpy.types.Object): The object whose modifiers to apply.
        modifier_mode (str): Which modifiers to apply ("NONE", "VISIBLE", "RENDER").

    Returns:
        list: (modifier_name, reason) for each modifier that should have been
            applied but could not be. Those modifiers are left out of the
            export.
    """
    failed_modifiers = []
    if not obj or obj.type != "MESH":
        return failed_modifiers

    # Skip all modifier application if mode is NONE
    if modifier_mode == "NONE":
        return failed_modifiers

    current_mode = obj.mode
    MeshOperations.safe_mode_set(obj, "OBJECT")

    override = bpy.context.copy()
    override["object"] = obj
    override["active_object"] = obj
    override["selected_objects"] = [obj]
    override["selected_editable_objects"] = [obj]
    applied_modifiers = []
    poly_count = len(obj.data.polygons)
    is_large_mesh = poly_count > LARGE_MESH_THRESHOLD

    try:
        for modifier in obj.modifiers[:]:  # Iterate over a copy
            should_apply = False

            # Determine if we should apply this modifier based on mode
            if modifier_mode == "VISIBLE":
                should_apply = modifier.show_viewport
            elif modifier_mode == "RENDER":
                should_apply = modifier.show_render

            if should_apply:
                mod_name = modifier.name
                try:
                    with bpy.context.temp_override(**override):
                        bpy.ops.object.modifier_apply(modifier=mod_name)
                    applied_modifiers.append(mod_name)

                    # Memory cleanup for large meshes after every 3 modifiers
                    if is_large_mesh and len(applied_modifiers) % 3 == 0:
                        MeshOperations.update_mesh_data(obj, with_memory_cleanup=True)

                except (RuntimeError, ReferenceError) as e:
                    failed_modifiers.append((mod_name, describe_error(e)))
    finally:
        if obj.mode != current_mode:
            bpy.ops.object.mode_set(mode=current_mode)

    return failed_modifiers


def compress_textures(obj, ratio, export_path=None, save_compressed=True):
    """
    Compresses textures based on decimation ratio with no user input required.

    Args:
        obj:    The mesh object whose textures should be compressed
        ratio:  The decimation ratio
                1.0 = full quality, 0.01 = heavy decimation
        export_path: Directory to save compressed textures to
        save_compressed: Whether to save compressed textures to disk

    Returns:
        List of modified image names for reporting
    """
    if not obj or obj.type != "MESH":
        return []


    # Get all materials on the object
    materials = obj.data.materials
    if not materials:
        return []


    modified_images = []

    # First pass - collect all unique images and nodes using them
    image_nodes = {}  # {image: [nodes using this image]}
    for mat in materials:
        if not mat or not mat.node_tree:
            continue

        # Find all image texture nodes in the material
        for node in mat.node_tree.nodes:
            if node.type == "TEX_IMAGE" and node.image:
                if node.image not in image_nodes:
                    image_nodes[node.image] = []
                image_nodes[node.image].append((mat, node))

    # Nothing to do if no images found
    if not image_nodes:
        return []


    # Calculate compression amount based on decimation ratio
    compression_factor = max(ratio**0.9, 0.05)  # Limit max compression to 1/20
    min_dimension = 64  # Minimum texture size

    # Process each image
    for orig_img, nodes_using_img in image_nodes.items():
        try:
            # Skip packed, or invalid images
            if not orig_img.has_data or orig_img.size[0] == 0 or orig_img.size[1] == 0:
                continue

            # Skip already compressed images
            # (but allow recompression if different ratio)
            if orig_img.name.endswith("_LOD"):
                continue

            # Calculate new resolution
            orig_width, orig_height = orig_img.size
            is_power_of_2 = (orig_width & (orig_width - 1) == 0) and (
                orig_height & (orig_height - 1) == 0
            )

            new_width = max(int(orig_width * compression_factor), min_dimension)
            new_height = max(int(orig_height * compression_factor), min_dimension)

            # Round to power of 2 if original was power of 2
            if is_power_of_2:
                new_width = 2 ** max(0, (new_width - 1).bit_length())
                new_height = 2 ** max(0, (new_height - 1).bit_length())

            # Skip if size hasn't changed
            if (new_width, new_height) == (orig_width, orig_height):
                continue

            # Create a copy of the original image with unique name based on ratio
            ratio_suffix = f"{int(ratio * 100):02d}"  # Convert 0.75 to "75"
            copy_name = f"{orig_img.name}_LOD{ratio_suffix}"

            # Check if copy already exists, reuse if it does
            copied_img = bpy.data.images.get(copy_name)
            if copied_img:
                # If dimensions don't match our target, recreate it
                if copied_img.size[0] != new_width or copied_img.size[1] != new_height:
                    bpy.data.images.remove(copied_img)
                    copied_img = None

            if not copied_img:
                # Create new image with proper dimensions
                copied_img = bpy.data.images.new(
                    name=copy_name,
                    width=new_width,
                    height=new_height,
                    alpha=True
                    if hasattr(orig_img, "alpha") and orig_img.alpha
                    else False,
                    float_buffer=orig_img.is_float
                    if hasattr(orig_img, "is_float")
                    else False,
                )

                # Copy pixel data from original and resize using a more reliable method
                if orig_img.has_data and len(orig_img.pixels) > 0:
                    try:
                        # Ensure original image is loaded and packed
                        if not orig_img.packed_file and orig_img.filepath:
                            orig_img.reload()

                        # Use a different approach: create at target size
                        # and use GPU for scaling
                        # First, save original to a temporary location
                        # if it has a filepath
                        import tempfile

                        if orig_img.filepath and os.path.exists(
                            bpy.path.abspath(orig_img.filepath)
                        ):
                            # Use the existing file
                            source_path = bpy.path.abspath(orig_img.filepath)
                            # Load the image into the new image and scale it
                            copied_img.filepath_raw = source_path
                            copied_img.reload()

                            # Now scale to target size
                            copied_img.scale(new_width, new_height)
                        else:
                            # Image is procedural or packed, save it temporarily
                            temp_file = tempfile.NamedTemporaryFile(
                                suffix=".png", delete=False
                            )
                            temp_file.close()

                            with temporary_image_file(temp_file.name) as temp_path:
                                # Save the original image to temp file
                                orig_img.filepath_raw = temp_path
                                orig_img.file_format = "PNG"
                                orig_img.save()

                                # Load the image into the new image and scale it
                                copied_img.filepath_raw = temp_path
                                copied_img.reload()

                                # Now scale to target size
                                copied_img.scale(new_width, new_height)

                        # Copy other relevant properties
                        copied_img.colorspace_settings.name = (
                            orig_img.colorspace_settings.name
                        )

                    except (ReferenceError, RuntimeError, AttributeError, OSError):
                        # Clean up failed copy
                        if copied_img:
                            bpy.data.images.remove(copied_img)
                        continue


                # Save compressed texture to disk if requested
                if save_compressed and export_path:
                    try:
                        # Determine file extension from original
                        orig_ext = ".jpg"  # Default
                        if orig_img.filepath:
                            orig_ext = os.path.splitext(orig_img.filepath)[1] or ".jpg"
                        elif "." in orig_img.name:
                            orig_ext = "." + orig_img.name.split(".")[-1]

                        # Create compressed texture filename
                        base_name = os.path.splitext(orig_img.name)[0]
                        compressed_filename = f"{base_name}_LOD{ratio_suffix}{orig_ext}"
                        compressed_filepath = os.path.join(
                            export_path, compressed_filename
                        )

                        # Save the compressed texture
                        copied_img.filepath_raw = compressed_filepath
                        copied_img.file_format = (
                            "JPEG" if orig_ext.lower() in [".jpg", ".jpeg"] else "PNG"
                        )
                        copied_img.save()


                    except (ReferenceError, RuntimeError, OSError):
                        pass

            # Update material nodes to use the copied image
            for mat, node in nodes_using_img:
                node.image = copied_img

            modified_images.append(
                f"{orig_img.name} ({orig_width}x{orig_height} "
                f"→ {new_width}x{new_height})"
            )

            # Store original image reference on the object for restoration
            if "original_textures" not in obj:
                obj["original_textures"] = {}

            obj["original_textures"][copy_name] = orig_img.name

        except (ReferenceError, RuntimeError, AttributeError, KeyError):
            continue

    return modified_images


def restore_original_textures(obj):
    """
    Restores original textures after exportby replacing
    compressed copies with originals.

    Args:
        obj (bpy.types.Object): The object whose textures to restore.

    Returns:
        None
    """
    if not obj or obj.type != "MESH" or "original_textures" not in obj:
        return

    texture_map = obj.get("original_textures", {})
    if not texture_map:
        return


    # Get all materials on the object
    materials = obj.data.materials
    if not materials:
        return

    # Find all image texture nodes and restore originals
    for mat in materials:
        if not mat or not mat.node_tree:
            continue

        for node in mat.node_tree.nodes:
            if node.type == "TEX_IMAGE" and node.image:
                # Check if this is an LOD image that needs restoration
                if node.image.name in texture_map:
                    original_name = texture_map[node.image.name]
                    original_img = bpy.data.images.get(original_name)

                    if original_img:
                        node.image = original_img

    # Clean up the mapping
    del obj["original_textures"]

    # Delete any unused LOD textures
    try:
        for img in list(bpy.data.images):  # Use list to avoid iteration issues
            if "_LOD" in img.name and img.users == 0:
                bpy.data.images.remove(img)
    except (ReferenceError, RuntimeError):
        pass


def apply_decimate_modifier(obj, ratio, decimate_type, sym_axis="X", sym=False):
    """
    Adds, configures, and applies a Decimate modifier.

    Args:
        obj (bpy.types.Object): The object to apply the modifier to.
        ratio (float): The decimation ratio (0.0 to 1.0).
        decimate_type (str): The type of decimation to apply.
        sym_axis (str): The symmetry axis for decimation.
        sym (bool): Whether to apply symmetry.

    Returns:
        None
    """
    if not obj or obj.type != "MESH":
        return

    # Get initial poly count
    initial_poly_count = len(obj.data.polygons)

    # Memory optimisation for very large meshes before decimation
    if initial_poly_count > VERY_LARGE_MESH_THRESHOLD:
        MeshOperations.update_mesh_data(obj, with_memory_cleanup=True)

    current_mode = obj.mode
    MeshOperations.safe_mode_set(obj, "OBJECT")

    # Texture compression disabled - using simple external texture saving instead

    # Create and apply decimate modifier
    mod_name = "TempDecimate"
    dec_mod = obj.modifiers.new(name=mod_name, type="DECIMATE")
    dec_mod.decimate_type = decimate_type.upper()

    # Right now it only supports COLLAPSE
    if dec_mod.decimate_type == "COLLAPSE":
        dec_mod.ratio = ratio
        # Set use_symmetry first
        dec_mod.use_symmetry = sym
        # Only set the axis if symmetry is enabled
        if sym:
            # Ensure axis is valid before setting
            axis_upper = sym_axis.upper()
            if axis_upper not in {"X", "Y", "Z"}:
                obj.modifiers.remove(dec_mod)  # Clean up modifier
                raise ValueError(f"Invalid symmetry axis: {sym_axis}")

            dec_mod.symmetry_axis = axis_upper

    override = bpy.context.copy()
    override["object"] = obj
    override["active_object"] = obj
    override["selected_objects"] = [obj]
    override["selected_editable_objects"] = [obj]

    try:
        with bpy.context.temp_override(**override):
            bpy.ops.object.modifier_apply(modifier=mod_name)

        # Log final results
        final_poly_count = len(obj.data.polygons)
        actual_ratio = (
            final_poly_count / initial_poly_count if initial_poly_count > 0 else 0
        )

        # No texture compression details to log
        pass

    except Exception as e:
        if mod_name in obj.modifiers:
            try:
                obj.modifiers.remove(dec_mod)
            except (ReferenceError, RuntimeError):
                pass  # Modifier already gone or object invalid
        raise RuntimeError(f"Failed to apply Decimate modifier: {e}") from e
    finally:
        if obj.mode != current_mode:
            bpy.ops.object.mode_set(mode=current_mode)


def triangulate_mesh(obj, method="BEAUTY", keep_normals=True):
    """
    Add and apply a triangulate modifier.

    Args:
        obj (bpy.types.Object): The object to triangulate.
        method (str): The triangulation method to use.
        keep_normals (bool): Whether to keep custom normals.

    Returns:
        None
    """
    if not obj or obj.type != "MESH":
        return

    # "FAST" defers triangulation to the format exporter (use_triangles etc.), so the
    # separate modifier pass is skipped entirely - see export_object / the LOD-hierarchy
    # FBX call, which set the exporter's triangulate flag when this method is selected.
    if method == "FAST":
        return

    poly_count = len(obj.data.polygons)

    # Memory optimisation for large meshes before triangulation
    if poly_count > LARGE_MESH_THRESHOLD:
        MeshOperations.update_mesh_data(obj, with_memory_cleanup=True)

    current_mode = obj.mode
    MeshOperations.safe_mode_set(obj, "OBJECT")

    mod_name = "TempTriangulate"
    tri_mod = obj.modifiers.new(name=mod_name, type="TRIANGULATE")
    tri_mod.quad_method = method
    tri_mod.keep_custom_normals = keep_normals

    override = bpy.context.copy()
    override["object"] = obj
    override["active_object"] = obj
    override["selected_objects"] = [obj]
    override["selected_editable_objects"] = [obj]

    try:
        with bpy.context.temp_override(**override):
            bpy.ops.object.modifier_apply(modifier=mod_name)
    except (RuntimeError, ReferenceError):
        pass
    finally:
        if obj.mode != current_mode:
            bpy.ops.object.mode_set(mode=current_mode)


def is_normal_map(node, img):
    """
    Detect if a texture is likely a normal map based on various indicators.

    Args:
        node: The image texture node
        img: The image data

    Returns:
        bool: True if likely a normal map
    """
    # Check node name
    node_name_lower = node.name.lower()
    if any(term in node_name_lower for term in ["normal", "norm", "nrm", "bump"]):
        return True

    # Check image name
    img_name_lower = img.name.lower()
    if any(
        term in img_name_lower
        for term in ["normal", "norm", "nrm", "bump", "_n.", "_n_"]
    ):
        return True

    # Check if connected to Normal input
    for output in node.outputs:
        for link in output.links:
            if link.to_socket.name.lower() in ["normal", "normal map"]:
                return True

    # Check colorspace - normal maps are usually Non-Color
    if hasattr(img.colorspace_settings, "name"):
        if img.colorspace_settings.name in ["Non-Color", "Linear", "Raw"]:
            # Additional check - if it's connected to Base Color, it's not a normal map
            for output in node.outputs:
                for link in output.links:
                    if link.to_socket.name in ["Base Color", "Color"]:
                        return False
            return True

    return False


def get_texture_format_info(img):
    """
    Determine the best format to save a texture based on its properties.

    Args:
        img: The image data

    Returns:
        tuple: (format_string, has_alpha, is_hdr)
    """
    has_alpha = False
    is_hdr = False
    format_string = "JPEG"

    # Check if image has alpha
    if hasattr(img, "depth"):
        has_alpha = img.depth == 32  # RGBA
    elif hasattr(img, "channels"):
        has_alpha = img.channels == 4

    # Check if HDR
    if hasattr(img, "is_float"):
        is_hdr = img.is_float

    # Determine format based on properties
    if is_hdr:
        format_string = "HDR"
    elif has_alpha:
        format_string = "PNG"
    else:
        # Check original format
        if img.filepath:
            ext = os.path.splitext(img.filepath)[1].lower()
            if ext in [".png"]:
                format_string = "PNG"
            elif ext in [".tga", ".targa"]:
                format_string = "TARGA"
            elif ext in [".exr"]:
                format_string = "OPEN_EXR"

    return format_string, has_alpha, is_hdr


def save_external_textures(
    obj, export_dir, lod_suffix="", resize_textures=True, scene_props=None
):
    """
    Save textures used by the object to external files with LOD-appropriate sizes.
    Also updates material nodes to reference the external files for proper FBX export.

    Args:
        obj: The mesh object
        export_dir: Directory to save textures to
        lod_suffix: Suffix to add to texture names (e.g., "_LOD01")
        resize_textures: Whether to resize textures for LODs
        scene_props: Scene properties for texture settings

    Returns:
        Tuple: (List of saved texture filenames, Dict of original node
            references for restoration)
    """
    if not obj or obj.type != "MESH":
        return [], {}

    saved_textures = []
    original_references = {}  # Store original image references for restoration
    materials = obj.data.materials

    if not materials:
        return saved_textures, original_references

    # Determine target texture size based on LOD level (only if resizing is enabled)
    target_size = None
    if resize_textures and scene_props:
        if "LOD00" in lod_suffix:
            target_size = None  # Original size
        elif "LOD01" in lod_suffix:
            target_size = int(scene_props.mesh_export_lod1_texture_size)
        elif "LOD02" in lod_suffix:
            target_size = int(scene_props.mesh_export_lod2_texture_size)
        elif "LOD03" in lod_suffix:
            target_size = int(scene_props.mesh_export_lod3_texture_size)
        elif "LOD04" in lod_suffix:
            target_size = int(scene_props.mesh_export_lod4_texture_size)
        else:
            target_size = None  # Default to original


    for mat in materials:
        if not mat or not mat.node_tree:
            continue

        for node in mat.node_tree.nodes:
            if node.type == "TEX_IMAGE" and node.image:
                img = node.image

                # Skip if no data
                if not img.has_data:
                    continue

                # Detect texture type
                is_normal = is_normal_map(node, img)

                # Get format info
                format_string, has_alpha, is_hdr = get_texture_format_info(img)

                # Determine file extension based on format
                ext_map = {
                    "JPEG": ".jpg",
                    "PNG": ".png",
                    "TARGA": ".tga",
                    "HDR": ".hdr",
                    "OPEN_EXR": ".exr",
                }
                ext = ext_map.get(format_string, ".jpg")

                # Create external filename
                base_name = os.path.splitext(img.name)[0]
                external_filename = f"{base_name}{lod_suffix}{ext}"
                external_path = os.path.join(export_dir, external_filename)

                try:
                    # Ensure the image has data loaded
                    if not img.has_data and img.filepath:
                        img.reload()

                    # Save a copy of the image (with resizing if needed)
                    if img.has_data:
                        img_to_save = img
                        temp_img = None

                        # Check if we need to resize
                        orig_width, orig_height = img.size

                        # Adjust target size for normal maps if preservation is enabled
                        adjusted_target_size = target_size
                        if (
                            is_normal
                            and scene_props
                            and scene_props.mesh_export_preserve_normal_maps
                            and target_size
                        ):
                            # Keep normal maps at one LOD level higher
                            if "LOD02" in lod_suffix:
                                adjusted_target_size = int(
                                    scene_props.mesh_export_lod1_texture_size
                                )
                            elif "LOD03" in lod_suffix:
                                adjusted_target_size = int(
                                    scene_props.mesh_export_lod2_texture_size
                                )
                            elif "LOD04" in lod_suffix:
                                adjusted_target_size = int(
                                    scene_props.mesh_export_lod3_texture_size
                                )

                        # Only resize if image is larger than target (no upscaling)
                        needs_resize = adjusted_target_size is not None and (
                            orig_width > adjusted_target_size
                            or orig_height > adjusted_target_size
                        )

                        if needs_resize:
                            # Calculate new dimensions preserving aspect ratio
                            aspect_ratio = orig_width / orig_height

                            if orig_width > orig_height:
                                new_width = adjusted_target_size
                                new_height = int(adjusted_target_size / aspect_ratio)
                            else:
                                new_height = adjusted_target_size
                                new_width = int(adjusted_target_size * aspect_ratio)

                            # Ensure dimensions are at least 1
                            new_width = max(1, new_width)
                            new_height = max(1, new_height)


                            # Create a temporary resized copy
                            temp_img = img.copy()
                            temp_img.name = f"{img.name}_temp_resize"

                            # Scale the temporary image
                            temp_img.scale(new_width, new_height)
                            img_to_save = temp_img
                        else:
                            if adjusted_target_size is not None:
                                pass

                        # Set the save path and format, restoring both (and the
                        # scene's JPEG quality) afterwards even if saving fails,
                        # so the user's image is left as it was
                        original_filepath = img_to_save.filepath_raw
                        original_format = img_to_save.file_format
                        scene = bpy.context.scene
                        original_quality = scene.render.image_settings.quality
                        try:
                            img_to_save.filepath_raw = external_path
                            img_to_save.file_format = format_string

                            # Set JPEG quality if applicable
                            # (Blender's render settings affect image saving)
                            if format_string == "JPEG" and scene_props:
                                scene.render.image_settings.quality = (
                                    scene_props.mesh_export_texture_quality
                                )

                            img_to_save.save()
                        finally:
                            scene.render.image_settings.quality = original_quality
                            if temp_img:
                                # Temporary copy: discard rather than restore
                                bpy.data.images.remove(temp_img)
                            else:
                                img_to_save.filepath_raw = original_filepath
                                img_to_save.file_format = original_format

                        # Create a new image that references the external file
                        external_img = bpy.data.images.load(external_path)
                        external_img.name = f"{img.name}_external"

                        # Preserve colorspace settings
                        if hasattr(img, "colorspace_settings"):
                            external_img.colorspace_settings.name = (
                                img.colorspace_settings.name
                            )

                        # Store original reference for restoration
                        original_references[node] = img

                        # Update the material node to use the external image
                        node.image = external_img

                        saved_textures.append(external_filename)
                        size_info = f"{orig_width}x{orig_height}"
                        if needs_resize:
                            size_info += f" → {new_width}x{new_height}"
                        texture_type = "normal map" if is_normal else "texture"
                    else:
                        pass

                except (ReferenceError, RuntimeError, AttributeError, OSError, KeyError):
                    pass


    return saved_textures, original_references


def restore_material_references(original_references):
    """
    Restore original material node references and clean up external image references.

    Args:
        original_references: Dict mapping nodes to their original images
    """
    for node, original_img in original_references.items():
        try:
            # Get the external image we created
            external_img = node.image

            # Restore original image reference
            node.image = original_img

            # Remove the external image from Blender data
            if external_img and external_img.name.endswith("_external"):
                try:
                    bpy.data.images.remove(external_img)
                except ReferenceError:
                    # Image was already removed, which is fine
                    pass

        except (ReferenceError, AttributeError):
            # Node or image was already removed, which can happen during cleanup
            pass
        except RuntimeError:
            pass


def export_object(
    obj,
    file_path,
    scene_props,
    export_scale=1.0,
    use_existing_selection=False,
    include_empties=False,
    extra_objects=None,
    lod_level=None,
):
    """
    Exports a single object or current selection using scene properties.

    Args:
        obj (bpy.types.Object): The object to export
            (or representative object for batch).
        file_path (str): The file path for the export.
        scene_props (bpy.types.PropertyGroup): Scene properties for export.
        export_scale (float): Scale factor to apply during export.
        use_existing_selection (bool): If True, uses current scene selection instead of
            creating temp context. Used for batch exports. Defaults to False.
        include_empties (bool): If True, includes EMPTY objects in FBX/glTF exports.
            Used for attachment points. Defaults to False.
        extra_objects (list, optional): Additional objects (e.g. attachment empties,
            collision meshes) to select alongside ``obj`` for single-object exports.
            Ignored when ``use_existing_selection`` is True. Defaults to None.
        lod_level (int, optional): LOD level of ``obj`` when it is exported as
            its own LOD file. Sets the texture suffix, size and quality.
            Defaults to None (not a LOD export).

    Returns:
        bool: True once the file has been written.

    Raises:
        ExportFormatError: If the export fails, with the reason.
    """
    fmt = scene_props.mesh_export_format
    # base_file_path = os.path.splitext(file_path)[0] # Ensure no extension yet
    base_file_path = file_path

    # "Fast" triangulation defers to the format exporter (use_triangles etc.) instead
    # of the separate triangulate_mesh pass, which is skipped for this method.
    exporter_triangulate = (
        scene_props.mesh_export_tri and scene_props.mesh_export_tri_method == "FAST"
    )

    # Handle GLTF format extensions
    if fmt == "GLTF":
        if scene_props.mesh_export_gltf_type == "GLB":
            export_filepath = f"{base_file_path}.glb"
        else:
            export_filepath = f"{base_file_path}.gltf"
    else:
        export_filepath = f"{base_file_path}.{fmt.lower()}"

    # Texture settings for this LOD level. The level is passed in rather than
    # read from the object's name, which the user is free to choose. Reduced
    # LODs use the Texture Compression setting; LOD0 and non-LOD exports keep
    # full quality.
    if lod_level:
        export_quality = scene_props.mesh_export_texture_quality
        downscale_size = USD_LOD_DOWNSCALE_SIZES.get(lod_level, "KEEP")
    else:
        export_quality = 100
        downscale_size = "KEEP"

    # Check mesh size and optimise if needed
    mesh_size = len(obj.data.polygons) if obj.data else 0
    if mesh_size > LARGE_MESH_THRESHOLD:
        MeshOperations.update_mesh_data(obj, with_memory_cleanup=True)
        MeshOperations.update_view_layer()

    # Save external textures if not embedding
    external_textures = []
    original_references = {}
    if not scene_props.mesh_export_embed_textures:
        export_dir = os.path.dirname(export_filepath)
        lod_suffix = f"_LOD{lod_level:02d}" if lod_level is not None else ""

        external_textures, original_references = save_external_textures(
            obj,
            export_dir,
            lod_suffix,
            scene_props.mesh_export_resize_textures,
            scene_props,
        )


    # Convert axis values for OBJ and STL export
    def convert_axis_for_export(axis_value):
        """Convert axis values like '-Z' to 'NEGATIVE_Z' for OBJ/STL export."""
        if axis_value.startswith("-"):
            return f"NEGATIVE_{axis_value[1]}"
        return axis_value

    # Use existing selection for batch exports, or create temp context
    # for single exports
    selection_context = (
        contextlib.nullcontext()
        if use_existing_selection
        else temp_selection_context(
            bpy.context,
            active_object=obj,
            selected_objects=[obj] + list(extra_objects or []),
        )
    )

    with selection_context:
        export_objects = (
            list(bpy.context.selected_objects)
            if use_existing_selection
            else [obj] + list(extra_objects or [])
        )
        # Closed in the finally below, once the exporter has run
        names = contextlib.ExitStack()
        try:
            names.enter_context(exact_export_names(export_objects))
            if fmt == "FBX":
                # Determine object types to export
                fbx_object_types = {"MESH", "EMPTY"} if include_empties else {"MESH"}
                fbx_objects = export_objects
                fbx_forward, fbx_up = resolve_fbx_axes(
                    scene_props.mesh_export_coord_forward,
                    scene_props.mesh_export_coord_up,
                )
                with baked_fbx_export_space(
                    fbx_objects,
                    scene_props.mesh_export_coord_forward,
                    scene_props.mesh_export_coord_up,
                    export_scale,
                ):
                    bpy.ops.export_scene.fbx(
                        filepath=export_filepath,
                        use_selection=True,
                        # Axis conversion and export scale are baked into the
                        # hierarchy by baked_fbx_export_space above, so run the
                        # exporter with NEUTRAL settings: bake_space_transform=False
                        # writes the baked geometry raw (fast: skips the slow
                        # per-vertex bake loop, Blender T39251), and
                        # global_scale=1/100 with apply_unit_scale=False +
                        # FBX_SCALE_NONE cancels the exporter's forced x100 on
                        # the node while keeping UnitScaleFactor=1.0 in the
                        # header (issue #9). use_space_transform=False writes
                        # the chosen axes to the header (as the LodGroup export
                        # does) without rotating the already-converted data.
                        global_scale=1.0 / METERS_TO_CENTIMETERS,
                        axis_forward=fbx_forward,
                        axis_up=fbx_up,
                        use_space_transform=False,
                        bake_space_transform=False,
                        apply_unit_scale=False,
                        apply_scale_options="FBX_SCALE_NONE",
                        object_types=fbx_object_types,
                        path_mode="STRIP"
                        if not scene_props.mesh_export_embed_textures
                        else "COPY",
                        embed_textures=scene_props.mesh_export_embed_textures,
                        mesh_smooth_type=scene_props.mesh_export_smoothing,
                        use_mesh_modifiers=False,  # Handled by apply_mesh_modifiers
                        # Off unless "Fast" method: then the exporter triangulates here
                        # instead of the separate triangulate_mesh pass.
                        use_triangles=exporter_triangulate,
                    )
            elif fmt == "OBJ":
                bpy.ops.wm.obj_export(
                    filepath=export_filepath,
                    export_selected_objects=True,
                    # Pass scale to exporter instead of applying to mesh
                    global_scale=export_scale,
                    forward_axis=convert_axis_for_export(
                        scene_props.mesh_export_coord_forward
                    ),
                    up_axis=convert_axis_for_export(scene_props.mesh_export_coord_up),
                    export_materials=True,
                    path_mode="STRIP",  # OBJ doesn't embed textures
                    export_normals=True,
                    export_smooth_groups=True,
                    apply_modifiers=False,  # Handled by apply_mesh_modifiers
                    # Off unless "Fast" method (exporter-side triangulation).
                    export_triangulated_mesh=exporter_triangulate,
                )
            elif fmt == "GLTF":
                # GLTF doesn't support global scale - warn if scale is not 1.0
                if abs(export_scale - 1.0) > 1e-6:
                    pass

                # For GLTF, textures are always embedded in GLB or copied with GLTF
                bpy.ops.export_scene.gltf(
                    filepath=export_filepath,
                    use_selection=True,
                    export_format=scene_props.mesh_export_gltf_type,
                    export_apply=False,  # Transforms/Mods applied manually
                    export_texcoords=True,  # Explicitly export UVs
                    export_normals=True,
                    export_tangents=False,
                    export_materials=scene_props.mesh_export_gltf_materials,
                    export_vertex_color="MATERIAL",
                    export_cameras=False,
                    export_lights=False,
                    export_skins=False,  # Disable skin export to reduce size
                    export_animations=False,  # Disable animation export to reduce size
                    export_extras=False,  # Disable extras to reduce size
                    export_yup=True,  # Use Y-Up coordinate system
                    # Texture settings
                    export_texture_dir="",  # Export textures to same directory as GLTF
                    export_jpeg_quality=export_quality,
                    export_image_quality=export_quality,
                    export_def_bones=False,  # Don't export bones
                    # Enable Draco compression for geometry based on user setting
                    export_draco_mesh_compression_enable=(
                        scene_props.mesh_export_use_draco_compression
                    ),
                    export_draco_mesh_compression_level=6,
                    export_draco_position_quantization=14,
                    export_draco_normal_quantization=10,
                    export_draco_texcoord_quantization=12,
                )
            elif fmt == "USD":
                # USD doesn't support global scale - warn if scale is not 1.0
                if abs(export_scale - 1.0) > 1e-6:
                    pass

                bpy.ops.wm.usd_export(
                    filepath=export_filepath,
                    selected_objects_only=True,
                    export_global_forward_selection=(
                        convert_axis_for_export(scene_props.mesh_export_coord_forward)
                    ),
                    export_global_up_selection=(
                        convert_axis_for_export(scene_props.mesh_export_coord_up)
                    ),
                    export_meshes=True,
                    export_materials=True,
                    export_normals=True,
                    generate_preview_surface=False,
                    use_instancing=False,
                    evaluation_mode="RENDER",
                    # Off unless "Fast" method (exporter-side triangulation).
                    triangulate_meshes=exporter_triangulate,
                    # Need to add a prop to track material quality
                    usdz_downscale_size=downscale_size,
                    # Blender 4.4+ replaced the boolean `export_textures` with
                    # the `export_textures_mode` enum; "NEW" copies textures
                    # alongside the export (the old True behaviour).
                    export_textures_mode="NEW",
                    overwrite_textures=True,
                )
            elif fmt == "STL":
                bpy.ops.wm.stl_export(
                    filepath=export_filepath,
                    export_selected_objects=True,
                    # Pass scale to exporter instead of applying to mesh
                    global_scale=export_scale,
                    forward_axis=convert_axis_for_export(
                        scene_props.mesh_export_coord_forward
                    ),
                    up_axis=convert_axis_for_export(scene_props.mesh_export_coord_up),
                    apply_modifiers=False,  # Handled by apply_mesh_modifiers
                )
            else:
                raise ExportFormatError(f"Unsupported export format '{fmt}'")

            # Get file size
            file_size = os.path.getsize(export_filepath)
            file_size_mb = file_size / (1024 * 1024)

            # Calculate approximate size breakdown for GLTF/GLB
            size_info = f"Size: {file_size_mb:.2f} MB"

            # Add external texture info if any were saved
            if external_textures:
                export_dir = os.path.dirname(export_filepath)
                total_texture_size = 0

                for tex_filename in external_textures:
                    tex_path = os.path.join(export_dir, tex_filename)
                    try:
                        total_texture_size += os.path.getsize(tex_path)
                    except OSError:
                        pass

                if total_texture_size > 0:
                    texture_size_mb = total_texture_size / (1024 * 1024)
                    size_info += (
                        f" + {len(external_textures)} texture(s): "
                        f"{texture_size_mb:.2f} MB"
                    )
                    size_info += f" (Total: {file_size_mb + texture_size_mb:.2f} MB)"

            # For GLTF JSON format, also check for other texture files
            elif fmt == "GLTF" and scene_props.mesh_export_gltf_type == "GLTF_SEPARATE":
                export_dir = os.path.dirname(export_filepath)
                texture_files = []
                total_texture_size = 0

                # Look for common image formats in the same directory
                for ext in [".jpg", ".jpeg", ".png", ".webp"]:
                    pattern = os.path.join(export_dir, f"*{ext}")
                    import glob

                    texture_files.extend(glob.glob(pattern))

                if texture_files:
                    for tex_file in texture_files:
                        try:
                            total_texture_size += os.path.getsize(tex_file)
                        except OSError:
                            pass

                    texture_size_mb = total_texture_size / (1024 * 1024)
                    size_info += (
                        f" + {len(texture_files)} texture(s): {texture_size_mb:.2f} MB"
                    )
                    size_info += f" (Total: {file_size_mb + texture_size_mb:.2f} MB)"

            elif fmt == "GLTF" and scene_props.mesh_export_gltf_type == "GLB":
                # Rough estimate: with compression, ~100 bytes per triangle
                estimated_mesh_size_mb = (mesh_size * 100) / (1024 * 1024)
                estimated_texture_size_mb = file_size_mb - estimated_mesh_size_mb
                if estimated_texture_size_mb > 0:
                    size_info += (
                        f" (est. mesh: {estimated_mesh_size_mb:.1f} MB, "
                        f"textures: {estimated_texture_size_mb:.1f} MB)"
                    )

        except Exception as e:
            # Pass the reason on, so the operator can report it to the user
            raise ExportFormatError(describe_error(e)) from e
        finally:
            names.close()
            # Restore original material references if we modified them
            if original_references:
                restore_material_references(original_references)

    return True


def calculate_progressive_ratio(target_ratio, previous_ratio):
    """
    Calculate the decimation ratio needed to go from previous LOD to target LOD.

    Args:
        target_ratio (float): The target ratio from the original mesh
            (e.g., 0.5 for 50%)
        previous_ratio (float): The ratio of the previous LOD from original
            (e.g., 0.75 for 75%)

    Returns:
        float: The ratio to apply to get from previous LOD to target LOD
    """
    if previous_ratio <= 0:
        return target_ratio
    return target_ratio / previous_ratio


def cleanup_object(obj, obj_name_for_log):
    """
    Removes the specified object, handling potential errors.

    Args:
        obj (bpy.types.Object): The object to clean up.
        obj_name_for_log (str): The name to log for the object.

    Returns:
        None
    """
    if not obj:
        return
    log_name = obj_name_for_log if obj_name_for_log else "unnamed object"

    # No texture restoration needed with the new simple system
    pass

    # Then remove the object
    try:
        # Empties have no data: only meshes need the data clean-up below
        mesh_data = obj.data if obj.type == "MESH" else None
        num_users = mesh_data.users if mesh_data else 0
        poly_count = len(mesh_data.polygons) if mesh_data else 0
        was_large_mesh = poly_count > LARGE_MESH_THRESHOLD

        bpy.data.objects.remove(obj, do_unlink=True)

        # If the mesh data had only this object as a user, remove it too
        if num_users == 1 and mesh_data:
            try:
                # Clear geometry data for large meshes to free memory immediately
                if was_large_mesh and hasattr(mesh_data, "clear_geometry"):
                    mesh_data.clear_geometry()
                bpy.data.meshes.remove(mesh_data)
            except (ReferenceError, RuntimeError):
                pass

        # Force garbage collection for large meshes
        if was_large_mesh:
            MemoryManager.request_cleanup(force=True)

    except (ReferenceError, RuntimeError):
        pass


# --- Preset System Helper Functions ---


def get_shipped_preset_directory() -> str:
    """Get the read-only presets folder that ships inside the extension.

    These files are factory defaults only. Blender replaces the extension
    folder on every update and it may be read-only, so nothing is ever
    written here.
    """
    addon_dir = os.path.dirname(os.path.realpath(__file__))
    return os.path.join(addon_dir, PRESET_DIRECTORY_NAME)


def get_preset_directory() -> str:
    """Get the writable directory for storing presets, creating it if needed.

    Presets live in the extension's user directory, which Blender keeps
    across extension updates. When the add-on is installed the legacy way
    (not as an extension), there is no user directory, so the presets
    folder beside the add-on is used instead.

    Returns:
        Absolute path to the presets directory

    Raises:
        ResourceError: If directory cannot be created
    """
    try:
        return bpy.utils.extension_path_user(
            __package__, path=PRESET_DIRECTORY_NAME, create=True
        )
    except ValueError:
        # Not running as an extension (legacy add-on install)
        pass
    except OSError as e:
        raise ResourceError(f"Failed to create preset directory: {e}")

    preset_dir = get_shipped_preset_directory()
    if not os.path.exists(preset_dir):
        try:
            os.makedirs(preset_dir)
        except OSError as e:
            raise ResourceError(f"Failed to create preset directory: {e}")

    return preset_dir


def list_available_presets() -> List[str]:
    """List all available preset names (without file extension).

    Returns:
        List of preset names sorted alphabetically

    Example:
        >>> list_available_presets()
        ['godot_game', 'unity_mobile', 'unreal_archviz']
    """
    try:
        preset_dir = get_preset_directory()
    except ResourceError as e:
        return []

    if not os.path.exists(preset_dir):
        return []

    presets = []
    for filename in os.listdir(preset_dir):
        if filename.endswith(PRESET_FILE_EXTENSION):
            # Remove extension from name
            preset_name = filename[: -len(PRESET_FILE_EXTENSION)]
            presets.append(preset_name)

    return sorted(presets)


def validate_preset_name(name: str) -> bool:
    """Validate a preset name for illegal characters and length.

    Args:
        name: The preset name to validate

    Returns:
        True if valid

    Raises:
        ValidationError: If name is invalid with specific reason

    Example:
        >>> validate_preset_name("my_preset")
        True
        >>> validate_preset_name("preset/with/slashes")
        ValidationError: Preset name contains illegal characters
    """
    if not name:
        raise ValidationError("Preset name cannot be empty")

    if len(name) > MAX_PRESET_NAME_LENGTH:
        raise ValidationError(
            f"Preset name exceeds {MAX_PRESET_NAME_LENGTH} characters"
        )

    # Check for illegal filesystem characters
    illegal_chars = r'[<>:"/\\|?*]'
    if re.search(illegal_chars, name):
        raise ValidationError(
            'Preset name contains illegal characters: < > : " / \\ | ? *'
        )

    # Check for reserved names on Windows
    reserved_names = {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    }
    if name.upper() in reserved_names:
        raise ValidationError(
            f"Preset name '{name}' is reserved by the operating system"
        )

    return True


# Preset bookkeeping properties: these describe which preset is active rather
# than export settings, so they are never written to or read from a preset.
# Setting the selector in particular fires load_preset_on_change, which would
# load a different preset partway through applying this one.
PRESET_STATE_PROPERTIES = frozenset(
    {
        "mesh_export_current_preset",
        "mesh_export_preset_selector",
        "mesh_export_preset_modified",
        "mesh_export_preset_is_builtin",
    }
)


def serialise_settings_to_dict(settings) -> dict:
    """Convert PropertyGroup to JSON-compatible dictionary.

    Serialises all export settings including format, scale, units, axis,
    LOD settings, texture settings, naming conventions, etc.

    Args:
        settings: MeshExporterSettings PropertyGroup instance

    Returns:
        Dictionary with property names as keys and values

    Example:
        >>> settings = context.scene.mesh_exporter
        >>> data = serialise_settings_to_dict(settings)
        >>> data['mesh_export_format']
        'FBX'
    """
    data = {}

    # Get all properties from the PropertyGroup
    # Exclude special properties and the current preset name
    for prop_name in dir(settings):
        # Skip private attributes, methods, and special properties
        if (
            prop_name.startswith("_")
            or prop_name.startswith("bl_")
            or prop_name.startswith("rna_")
        ):
            continue

        # Skip preset bookkeeping properties
        if prop_name in PRESET_STATE_PROPERTIES:
            continue

        # Skip methods and built-in attributes
        if callable(getattr(settings, prop_name, None)):
            continue

        # Get property value
        try:
            value = getattr(settings, prop_name)
            # Only include property types that are JSON-serialisable
            if isinstance(value, (str, int, float, bool)):
                data[prop_name] = value
        except (AttributeError, TypeError):
            # Skip properties that can't be accessed
            continue

    return data


def deserialise_settings_from_dict(settings, data: dict) -> None:
    """Apply dictionary values to PropertyGroup settings.

    Args:
        settings: MeshExporterSettings PropertyGroup instance
        data: Dictionary with property names and values

    Raises:
        ProcessingError: If critical settings cannot be applied

    Example:
        >>> settings = context.scene.mesh_exporter
        >>> data = {'mesh_export_format': 'FBX', 'mesh_export_scale': 1.0}
        >>> deserialise_settings_from_dict(settings, data)
    """
    errors = []
    applied_count = 0
    skipped_count = 0

    for prop_name, value in data.items():
        # Skip preset bookkeeping properties (older presets may contain them)
        if prop_name in PRESET_STATE_PROPERTIES:
            continue

        # Check if property exists on settings
        if not hasattr(settings, prop_name):
            skipped_count += 1
            continue

        # Try to set the property
        try:
            setattr(settings, prop_name, value)
            applied_count += 1
        except (AttributeError, TypeError) as e:
            error_msg = f"Failed to set {prop_name} = {value}: {e}"
            errors.append(error_msg)


    if errors:
        # Log errors but don't raise exception - partial loading is acceptable
        pass


def initialise_builtin_presets() -> None:
    """Create JSON files for built-in presets if they don't exist.

    This function should be called on addon registration to ensure built-in
    presets are available as files. Also creates "Custom 01" as the first
    user preset.

    Example:
        >>> initialise_builtin_presets()
        # Creates Godot.json, Unity.json, Unreal.json (built-in)
        # Creates Custom 01.json (user preset)
    """
    try:
        preset_dir = get_preset_directory()
    except ResourceError as e:
        return

    # Seed the user preset folder from the presets shipped with the extension.
    # Existing files are never overwritten, so user changes survive updates.
    shipped_dir = get_shipped_preset_directory()
    if os.path.isdir(shipped_dir) and os.path.realpath(
        shipped_dir
    ) != os.path.realpath(preset_dir):
        for filename in os.listdir(shipped_dir):
            if not filename.endswith(PRESET_FILE_EXTENSION):
                continue
            target = os.path.join(preset_dir, filename)
            if os.path.exists(target):
                continue
            try:
                shutil.copyfile(os.path.join(shipped_dir, filename), target)
            except OSError:
                pass

    # Create built-in presets
    for preset_name in builtin_presets.get_builtin_preset_names():
        filename = preset_name + PRESET_FILE_EXTENSION
        filepath = os.path.join(preset_dir, filename)

        # Only create if doesn't exist (don't overwrite user modifications)
        if not os.path.exists(filepath):
            try:
                preset_data = builtin_presets.get_builtin_preset_data(preset_name)
                with open(filepath, "w", encoding="utf-8") as f:
                    json.dump(preset_data, f, indent=2, sort_keys=True)
            except (OSError, IOError):
                pass

    # Create "Custom 01" as first user preset (not built-in)
    custom_preset_name = "Custom 01"
    custom_filename = custom_preset_name + PRESET_FILE_EXTENSION
    custom_filepath = os.path.join(preset_dir, custom_filename)

    if not os.path.exists(custom_filepath):
        try:
            # Define Custom 01 settings (generic template)
            custom_preset_data = {
                "metadata": {
                    "description": (
                        "Generic custom preset template "
                        "(FBX, Z-up, Y-forward, meters)"
                    ),
                    "icon": "FILE_3D",
                    "is_builtin": False,
                    "created": datetime.now().isoformat(),
                    "modified": datetime.now().isoformat(),
                },
                "settings": {
                    # Export format
                    "mesh_export_format": "FBX",
                    "mesh_export_gltf_type": "GLB",
                    "mesh_export_gltf_materials": "EXPORT",
                    "mesh_export_use_draco_compression": False,
                    # Coordinate system
                    "mesh_export_coord_up": "Z",
                    "mesh_export_coord_forward": "Y",
                    # Scale and units
                    "mesh_export_scale": 1.0,
                    "mesh_export_units": "METERS",
                    # Transform
                    "mesh_export_zero_location": True,
                    "mesh_export_smoothing": "FACE",
                    # Triangulation
                    "mesh_export_tri": True,
                    "mesh_export_tri_method": "BEAUTY",
                    "mesh_export_keep_normals": True,
                    # Modifiers
                    "mesh_export_apply_modifiers": "VISIBLE",
                    # Naming
                    "mesh_export_naming_enabled": False,
                    "mesh_export_prefix": "",
                    "mesh_export_suffix": "",
                    "mesh_export_naming_convention": "GODOT",
                    # Export indicators
                    "mesh_export_show_indicators": True,
                    # LOD settings
                    "mesh_export_lod": False,
                    "mesh_export_lod_count": 4,
                    "mesh_export_lod_symmetry": False,
                    "mesh_export_lod_symmetry_axis": "X",
                    "mesh_export_lod_type": "COLLAPSE",
                    "mesh_export_lod_hierarchy": True,
                    # Texture settings
                    "mesh_export_resize_textures": True,
                    "mesh_export_texture_quality": 85,
                    "mesh_export_lod1_texture_size": "2048",
                    "mesh_export_lod2_texture_size": "1024",
                    "mesh_export_lod3_texture_size": "512",
                    "mesh_export_lod4_texture_size": "256",
                    "mesh_export_preserve_normal_maps": True,
                    "mesh_export_embed_textures": True,
                    # LOD ratios
                    "mesh_export_lod_ratio_01": 0.75,
                    "mesh_export_lod_ratio_02": 0.50,
                    "mesh_export_lod_ratio_03": 0.25,
                    "mesh_export_lod_ratio_04": 0.10,
                },
            }

            with open(custom_filepath, "w", encoding="utf-8") as f:
                json.dump(custom_preset_data, f, indent=2, sort_keys=True)
        except (OSError, IOError):
            pass

    # Refresh the preset enum cache after initialization
    from . import properties

    properties.refresh_preset_items_cache()


def get_preset_icon(preset_name: str) -> str:
    """Get the appropriate icon for a preset.

    Args:
        preset_name: Name of the preset

    Returns:
        Blender icon identifier string

    Example:
        >>> get_preset_icon("Godot")
        'COMMUNITY'
        >>> get_preset_icon("My Custom Preset")
        'FILE_3D'
    """
    # Check if it's a built-in preset
    if builtin_presets.is_builtin_preset(preset_name):
        return builtin_presets.get_builtin_preset_icon(preset_name)

    # User preset - use generic icon
    return "FILE_3D"


def get_preset_description(preset_name: str) -> str:
    """Get the description for a preset.

    Args:
        preset_name: Name of the preset

    Returns:
        Description string (empty for user presets without metadata)

    Example:
        >>> get_preset_description("Godot")
        'Optimised for Godot 4.x (Y-up, Z-forward, meters, snake_case)'
    """
    # Check if it's a built-in preset
    if builtin_presets.is_builtin_preset(preset_name):
        return builtin_presets.get_builtin_preset_description(preset_name)

    # Try to get description from JSON file metadata
    try:
        preset_dir = get_preset_directory()
        filename = preset_name + PRESET_FILE_EXTENSION
        filepath = os.path.join(preset_dir, filename)

        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
                if "metadata" in data and "description" in data["metadata"]:
                    return data["metadata"]["description"]
    except (OSError, IOError, json.JSONDecodeError):
        pass

    return ""


# Parsed preset settings by preset name, so the panel can compare the current
# settings against the active preset on every redraw without reading the file.
_preset_settings_cache = {}


def clear_preset_settings_cache() -> None:
    """Forget cached preset settings after preset files change."""
    _preset_settings_cache.clear()


def read_preset_settings(preset_name: str) -> dict:
    """Read the settings a preset applies.

    A built-in preset's file may predate settings added in a later version
    (the file is never overwritten, to keep the user's changes). Its missing
    settings are filled in from the factory defaults, so the preset still
    sets everything it is meant to.

    Args:
        preset_name: Name of the preset to read

    Returns:
        Dictionary of property names and values

    Raises:
        ResourceError: If the preset file is missing or cannot be read
    """
    cached = _preset_settings_cache.get(preset_name)
    if cached is not None:
        return cached

    filepath = os.path.join(
        get_preset_directory(), preset_name + PRESET_FILE_EXTENSION
    )
    if not os.path.exists(filepath):
        raise ResourceError(f"Preset '{preset_name}' not found")

    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, IOError) as e:
        raise ResourceError(f"Failed to read preset file: {e}") from e
    except json.JSONDecodeError as e:
        raise ResourceError(f"Invalid preset file format: {e}") from e

    # Handle both the current format (with metadata) and the old one, in
    # which the entire file is settings
    saved_settings = data.get("settings", data) if isinstance(data, dict) else {}
    if not isinstance(saved_settings, dict):
        # A hand-edited or damaged file, e.g. "settings": null. Callers
        # (including the panel's draw) only expect ResourceError.
        raise ResourceError(
            f"Invalid preset file format: 'settings' in '{preset_name}' "
            f"is not a group of settings"
        )

    settings_data = {}
    if builtin_presets.is_builtin_preset(preset_name):
        settings_data.update(
            builtin_presets.get_builtin_preset_data(preset_name)["settings"]
        )
    settings_data.update(saved_settings)

    _preset_settings_cache[preset_name] = settings_data
    return settings_data


def settings_match_preset(settings, preset_name: str) -> bool:
    """Check if current settings match a saved preset.

    Args:
        settings: MeshExporterSettings PropertyGroup instance
        preset_name: Name of the preset to compare against

    Returns:
        True if all settings match the saved preset, False otherwise

    Example:
        >>> settings = context.scene.mesh_exporter
        >>> settings_match_preset(settings, "Godot")
        False  # If settings have been modified
    """
    if not preset_name:
        return True  # No preset loaded, consider it matching

    try:
        saved_settings = read_preset_settings(preset_name)
    except ResourceError:
        return False

    for key, saved_value in saved_settings.items():
        if key in PRESET_STATE_PROPERTIES or not hasattr(settings, key):
            continue

        current_value = getattr(settings, key)
        if isinstance(current_value, float) and isinstance(
            saved_value, (int, float)
        ):
            # Blender stores floats in single precision, so 0.1 reads back
            # as 0.10000000149
            if not math.isclose(
                current_value, saved_value, rel_tol=1e-6, abs_tol=1e-6
            ):
                return False
        elif current_value != saved_value:
            return False

    return True


def get_all_preset_names() -> List[str]:
    """Get list of all preset names (built-in and user), sorted appropriately.

    Built-in presets come first in their defined order, followed by user
    presets in alphabetical order.

    Returns:
        List of all preset names

    Example:
        >>> get_all_preset_names()
        ['Godot', 'Unity', 'Unreal', 'Custom 01', 'my_preset_a', 'my_preset_b']
    """
    # Get built-in presets in order
    builtin_names = builtin_presets.get_builtin_preset_names()

    # Get user presets (exclude built-ins)
    user_names = []
    try:
        all_files = list_available_presets()
        for name in all_files:
            if name not in builtin_names:
                user_names.append(name)
    except OSError:
        pass

    # Sort user presets alphabetically
    user_names.sort()

    # Return built-ins first, then user presets
    return builtin_names + user_names


def reset_preset_to_builtin(preset_name: str) -> None:
    """Reset a built-in preset to its factory default settings.

    Args:
        preset_name: Name of the built-in preset to reset

    Raises:
        ValidationError: If preset is not a built-in
        ResourceError: If file cannot be written

    Example:
        >>> reset_preset_to_builtin("Godot")
        # Restores Godot preset to factory settings
    """
    if not builtin_presets.is_builtin_preset(preset_name):
        raise ValidationError(f"'{preset_name}' is not a built-in preset")

    try:
        preset_dir = get_preset_directory()
    except ResourceError as e:
        raise ResourceError(f"Cannot access preset directory: {e}")

    filename = preset_name + PRESET_FILE_EXTENSION
    filepath = os.path.join(preset_dir, filename)

    # Get factory default data
    preset_data = builtin_presets.get_builtin_preset_data(preset_name)

    # Write to file
    try:
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(preset_data, f, indent=2, sort_keys=True)
    except (OSError, IOError) as e:
        raise ResourceError(f"Failed to reset preset file: {e}")


# --- Operators ---


class MESH_OT_batch_export(Operator):
    """Exports selected mesh objects sequentially with status bar progress."""

    bl_idname = "mesh.batch_export"
    bl_label = "Export Selected Meshes"
    bl_options = {"REGISTER", "UNDO"}

    # Batch export filename (for dialog)
    batch_name: StringProperty(
        name="Batch Export Filename",
        description="Name for the combined batch export file (without extension)",
        default="",
        maxlen=MAX_FILENAME_LENGTH,
    )

    @classmethod
    def poll(cls, context):
        """Enable only if mesh, curve, or metaball objects are selected."""
        return any(
            obj.type in ["MESH", "CURVE", "META"] for obj in context.selected_objects
        )

    def invoke(self, context, event):
        """Show batch name selection dialog if in batch mode with multiple objects."""
        scene_props = context.scene.mesh_exporter

        # Get objects to export
        objects_to_export = [
            obj
            for obj in context.selected_objects
            if obj.type in ["MESH", "CURVE", "META"]
        ]

        # Check if we're in batch glTF mode with multiple objects
        is_batch_mode = (
            scene_props.mesh_export_format == "GLTF"
            and scene_props.mesh_export_gltf_batch_mode == "COMBINE"
            and len(objects_to_export) > 1
        )

        if is_batch_mode:
            # Pre-fill batch name with detected default
            self.batch_name = detect_batch_default_name(objects_to_export)

            # Show dialog
            return context.window_manager.invoke_props_dialog(self, width=400)
        else:
            # Single object or non-batch mode: skip dialog, use normal naming
            return self.execute(context)

    def draw(self, context):
        """Draw the batch export name selection dialog."""
        layout = self.layout
        scene_props = context.scene.mesh_exporter

        layout.label(text="Combined Filename:")
        # layout.separator()

        # Show filename text field
        # box = layout.box()
        # box.prop(self, "batch_name", text="")
        col = layout.column(align=True)
        col.prop(self, "batch_name", text="")

        # Show helpful note
        # layout.separator()
        col = layout.column(align=True)
        col.label(
            text=(
                "Pre-filled with the detected collection or object name. "
                "Edit if needed."
            ),
            icon="INFO",
        )
        col.label(text="For Godot we recommend using snake_case naming")

        # Show preview with naming convention applied
        if self.batch_name.strip():
            layout.separator()
            preview_box = layout.box()
            objects_to_export = [
                obj
                for obj in context.selected_objects
                if obj.type in ["MESH", "CURVE", "META"]
            ]
            preview_name = batch_export_preview_filename(
                objects_to_export, scene_props, self.batch_name
            )
            preview_box.label(
                text=f"Final filename: {preview_name}", icon="CHECKMARK"
            )

    def _validate_export_setup(self, context):
        """Validate objects and export path before processing.

        Returns:
            tuple: (objects_to_export, export_base_path, collections_to_export)

        Raises:
            ValidationError: If validation fails
        """
        scene_props = context.scene.mesh_exporter
        # Get selected objects for export
        objects_to_export = [
            obj
            for obj in context.selected_objects
            if obj.type in ["MESH", "CURVE", "META"]
        ]

        if not objects_to_export:
            raise ValidationError("No mesh, curve, or metaball objects selected.")

        # Exclude collision children from the standalone export list - they are
        # exported alongside their parent render mesh, not as their own files.
        if scene_props.mesh_export_include_collisions:
            filtered = []
            skipped_collisions = []
            for obj in objects_to_export:
                parent = obj.parent
                if parent is not None:
                    collision_children = {
                        child
                        for child, _ in get_collision_meshes(parent, scene_props)
                    }
                    if obj in collision_children:
                        skipped_collisions.append(obj.name)
                        continue
                filtered.append(obj)

            if skipped_collisions:
                pass
            objects_to_export = filtered

            if not objects_to_export:
                raise ValidationError(
                    "Only collision meshes were selected. Select their parent "
                    "render mesh (or disable 'Include Collision Meshes')."
                )

        # Check if we're in LOD hierarchy mode
        hierarchy_mode = (
            scene_props.mesh_export_lod
            and scene_props.mesh_export_lod_hierarchy
            and scene_props.mesh_export_format == "FBX"
        )

        # Validate export path
        if not scene_props.mesh_export_path.strip():
            raise ValidationError("Export path cannot be empty.")

        export_base_path = bpy.path.abspath(scene_props.mesh_export_path)

        # Check if path exists or can be created
        if not os.path.isdir(export_base_path):
            try:
                os.makedirs(export_base_path, exist_ok=True)
            except OSError as e:
                raise ResourceError(
                    f"Cannot create export directory '{export_base_path}': {e}"
                ) from e
            except Exception as e:
                raise ResourceError(
                    f"Unexpected error creating export directory: {e}"
                ) from e

        # Check if directory is writable
        if not os.access(export_base_path, os.W_OK):
            raise ResourceError(f"Export directory is not writable: {export_base_path}")

        return objects_to_export, export_base_path, hierarchy_mode

    def _process_object_hierarchy_export(
        self, obj, context, scene_props, export_base_path
    ):
        """Process individual object hierarchy export with LODs.

        Returns:
            tuple: (success_count, failed_list)
        """
        successful_exports = 0
        failed_exports = []
        temp_metaball_mesh = None
        temp_empties = []  # Track temporary empties for cleanup
        lod_objects = []
        parent_empty = None

        try:
            # Get LOD ratios
            lod_ratios_prop = [
                scene_props.mesh_export_lod_ratio_01,
                scene_props.mesh_export_lod_ratio_02,
                scene_props.mesh_export_lod_ratio_03,
                scene_props.mesh_export_lod_ratio_04,
            ]
            ratios = [1.0] + lod_ratios_prop[: scene_props.mesh_export_lod_count]

            # Create all LOD objects
            base_lod_obj = None

            for lod_level, target_ratio in enumerate(ratios):
                if lod_level == 0:
                    # LOD0: Create base copy with all processing
                    lod_obj, temp_metaball_mesh = create_export_copy(obj, context)

                    # Apply modifiers before setup bakes the transform, so they
                    # evaluate in the object's own local space, as in the viewport.
                    self._apply_modifiers(lod_obj, obj.name, scene_props)

                    # Setup object (naming, location, scale). This path exports
                    # directly below and keeps the FBX exporter's own space bake.
                    (lod_obj_name, base_name, export_scale) = setup_export_object(
                        lod_obj, obj.name, scene_props, lod_level
                    )

                    # Triangulate if needed
                    if scene_props.mesh_export_tri:
                        method = scene_props.mesh_export_tri_method
                        k_nrms = scene_props.mesh_export_keep_normals
                        triangulate_mesh(lod_obj, method, k_nrms)

                    base_lod_obj = lod_obj
                else:
                    # LOD1+: Create copy and apply progressive decimation

                    # Create a copy of the base LOD
                    lod_obj = base_lod_obj.copy()
                    lod_obj.data = base_lod_obj.data.copy()
                    context.collection.objects.link(lod_obj)

                    # Only rename for the LOD level: the copy already carries
                    # LOD0's scale, rotation and location.
                    lod_obj_name = rename_lod_object(lod_obj, base_name, lod_level)

                    # Apply decimation via the shared helper so the
                    # COLLAPSE-only ratio guard and symmetry handling stay
                    # consistent with the other LOD paths. Pass the absolute
                    # target_ratio: each hierarchy LOD is decimated from the
                    # full-density base copy, not progressively from the
                    # previous LOD.
                    apply_decimate_modifier(
                        lod_obj,
                        target_ratio,
                        scene_props.mesh_export_lod_type,
                        scene_props.mesh_export_lod_symmetry_axis,
                        scene_props.mesh_export_lod_symmetry,
                    )

                lod_objects.append(lod_obj)

            # Create hierarchy structure (base_lod_obj is LOD0, first in list).
            # Use base_name (prefix/convention applied) so the LodGroup node -
            # and therefore the imported engine asset - carries the prefix.
            parent_empty = create_lod_hierarchy(
                lod_objects[0], lod_objects[1:], base_name, context
            )

            # Handle attachment empties - parent to LOD0
            convention = resolve_naming(scene_props)[2]
            attachment_empties = get_attachment_empties(obj, scene_props)
            for empty in attachment_empties:
                empty_copy = copy_empty_for_export(
                    empty, lod_objects[0], context, convention, source_obj=obj
                )
                temp_empties.append(empty_copy)

            # Create slot empties if enabled - parent to LOD0
            slot_empties = create_slot_empties(obj, scene_props, context)
            for slot_empty in slot_empties:
                attach_export_child(
                    slot_empty, lod_objects[0], obj, slot_empty.matrix_world.copy()
                )
                temp_empties.append(slot_empty)

            # Handle collision meshes - parent to LOD0 (tracked in temp_empties
            # so they're selected for the inline FBX export below)
            collisions = get_collision_meshes(obj, scene_props)
            for idx, (collision_obj, shape) in enumerate(collisions):
                collision_copy = copy_collision_for_export(
                    collision_obj,
                    lod_objects[0],
                    base_name,
                    shape,
                    idx,
                    context,
                    scene_props,
                    source_obj=obj,
                )
                temp_empties.append(collision_copy)

            # Export the hierarchy as FBX
            # Use base_name which includes prefix/suffix but not LOD suffix
            export_path = os.path.join(export_base_path, f"{base_name}_LODGroup.fbx")

            # Select all LOD objects, parent, and empties for export
            bpy.ops.object.select_all(action="DESELECT")
            parent_empty.select_set(True)
            for lod_obj in lod_objects:
                lod_obj.select_set(True)
            for temp_empty in temp_empties:
                temp_empty.select_set(True)
            context.view_layer.objects.active = parent_empty

            # Determine object types based on whether we have empties
            fbx_object_types = {"MESH", "EMPTY"} if temp_empties else {"MESH", "EMPTY"}

            # Resolve a degenerate forward/up pair the same way as the
            # per-object FBX export, so both write the same axis header.
            fbx_forward, fbx_up = resolve_fbx_axes(
                scene_props.mesh_export_coord_forward,
                scene_props.mesh_export_coord_up,
            )

            # Export FBX with hierarchy, with every node carrying its exact name
            try:
                with exact_export_names(
                    [parent_empty] + lod_objects + temp_empties
                ):
                    bpy.ops.export_scene.fbx(
                        filepath=export_path,
                        use_selection=True,
                        # Match the per-object FBX export: bake scaling into the
                        # geometry (UnitScaleFactor=1.0) so Unreal imports at the
                        # correct scale (issue #9). export_scale already carries the
                        # units conversion from setup_export_object; divide by
                        # METERS_TO_CENTIMETERS to cancel the exporter's forced x100.
                        global_scale=export_scale / METERS_TO_CENTIMETERS,
                        apply_unit_scale=False,
                        apply_scale_options="FBX_SCALE_NONE",
                        axis_forward=fbx_forward,
                        axis_up=fbx_up,
                        # Bake axis conversion into geometry so it survives re-import
                        # (Blender T95408) - matches the per-object FBX export above.
                        bake_space_transform=True,
                        object_types=fbx_object_types,
                        use_mesh_modifiers=False,  # Already applied
                        # "Fast" method skips the separate triangulate pass, so let the
                        # exporter triangulate the LOD meshes here instead.
                        use_triangles=(
                            scene_props.mesh_export_tri
                            and scene_props.mesh_export_tri_method == "FAST"
                        ),
                        mesh_smooth_type=scene_props.mesh_export_smoothing,
                        use_tspace=True,
                        path_mode="COPY"
                        if scene_props.mesh_export_embed_textures
                        else "AUTO",
                        embed_textures=scene_props.mesh_export_embed_textures,
                    )
                successful_exports = len(lod_objects)  # All LODs including base
            except Exception as e:
                failed_exports.append((obj.name, f"export failed: {describe_error(e)}"))

        except Exception as e:
            failed_exports.append((obj.name, describe_error(e)))

        finally:
            # Clean up temporary empties
            for temp_empty in temp_empties:
                cleanup_object(
                    temp_empty, temp_empty.name if temp_empty else "temp_empty"
                )

            # Clean up temporary objects
            if parent_empty:
                try:
                    bpy.data.objects.remove(parent_empty, do_unlink=True)
                except (ReferenceError, RuntimeError):
                    pass

            for lod_obj in lod_objects:
                try:
                    bpy.data.objects.remove(lod_obj, do_unlink=True)
                except (ReferenceError, RuntimeError):
                    pass

            # Clean up temporary metaball mesh if it exists
            if temp_metaball_mesh:
                try:
                    # temp_metaball_mesh is an Object, we need to remove
                    # both object and mesh data
                    mesh_data = temp_metaball_mesh.data
                    bpy.data.objects.remove(temp_metaball_mesh, do_unlink=True)
                    if mesh_data:
                        bpy.data.meshes.remove(mesh_data, do_unlink=True)
                except (ReferenceError, RuntimeError):
                    pass

        return successful_exports, failed_exports

    def _process_lod_export(self, original_obj, context, scene_props, export_base_path):
        """Process LOD export for a single object.

        Returns:
            tuple: (success_count, failed_list)
        """

        # Get LOD ratios
        lod_ratios_prop = [
            scene_props.mesh_export_lod_ratio_01,
            scene_props.mesh_export_lod_ratio_02,
            scene_props.mesh_export_lod_ratio_03,
            scene_props.mesh_export_lod_ratio_04,
        ]
        ratios = [1.0] + lod_ratios_prop[: scene_props.mesh_export_lod_count]

        # Initialise tracking variables
        successful_exports = 0
        failed_exports = []
        base_lod_obj = None
        previous_ratio = 1.0
        base_name = None
        temp_metaball_mesh = None

        try:
            for lod_level, target_ratio in enumerate(ratios):
                lod_obj = None
                lod_obj_name = None

                try:
                    if lod_level == 0:
                        # LOD0: Create base copy with modifiers applied
                        lod_obj, temp_metaball_mesh = create_export_copy(
                            original_obj, context
                        )
                        # Apply modifiers before setup bakes the transform, so they
                        # evaluate in the object's own local space, as in the viewport.
                        self._apply_modifiers(lod_obj, original_obj.name, scene_props)
                        (lod_obj_name, base_name, export_scale) = setup_export_object(
                            lod_obj, original_obj.name, scene_props, lod_level
                        )
                        base_lod_obj = lod_obj
                    else:
                        # LOD1+: Reuse previous LOD with progressive decimation
                        if base_lod_obj is None:
                            raise RuntimeError("Base LOD object lost, cannot continue")


                        # Calculate progressive ratio
                        progressive_ratio = calculate_progressive_ratio(
                            target_ratio, previous_ratio
                        )

                        # Rename for current LOD only. LOD0 already applied the
                        # scale and rotation to this object, and
                        # export_scale still holds LOD0's value.
                        lod_obj_name = rename_lod_object(
                            base_lod_obj, base_name, lod_level
                        )

                        # Apply progressive decimation
                        apply_decimate_modifier(
                            base_lod_obj,
                            progressive_ratio,
                            scene_props.mesh_export_lod_type,
                            scene_props.mesh_export_lod_symmetry_axis,
                            scene_props.mesh_export_lod_symmetry,
                        )
                        lod_obj = base_lod_obj

                    # Triangulate if needed (applies to all LODs)
                    if scene_props.mesh_export_tri and lod_level == 0:
                        method = scene_props.mesh_export_tri_method
                        k_nrms = scene_props.mesh_export_keep_normals
                        triangulate_mesh(lod_obj, method, k_nrms)

                    # Export current LOD
                    lod_file_path = os.path.join(export_base_path, lod_obj_name)
                    export_object(
                        lod_obj,
                        lod_file_path,
                        scene_props,
                        export_scale,
                        lod_level=lod_level,
                    )
                    successful_exports += 1

                    # Update previous ratio for next iteration
                    previous_ratio = target_ratio

                except Exception as lod_e:
                    failed_exports.append(
                        (
                            original_obj.name,
                            f"LOD{lod_level:02d}: {describe_error(lod_e)}",
                        )
                    )
                    # Break the loop on error since subsequent LODs depend on previous
                    break

        finally:
            # Cleanup resources
            if base_lod_obj:
                cleanup_object(base_lod_obj, "base_lod_object")
            if temp_metaball_mesh:
                cleanup_object(temp_metaball_mesh, "temp_metaball_mesh")

            # Memory cleanup for large meshes
            if (
                original_obj.type == "MESH"
                and len(original_obj.data.polygons if original_obj.data else [])
                > LARGE_MESH_THRESHOLD
            ):
                MemoryManager.request_cleanup()

        return successful_exports, failed_exports

    def _process_single_export(
        self, original_obj, context, scene_props, export_base_path
    ):
        """Process non-LOD export for a single object.

        Returns:
            tuple: (success_count, failed_list)
        """
        export_obj = None
        export_obj_name = None
        temp_metaball_mesh = None
        temp_empties = []  # Track temporary empties for cleanup
        temp_collisions = []  # Track temporary collision copies for cleanup

        try:
            export_obj, temp_metaball_mesh = create_export_copy(original_obj, context)

            # Use context manager for the export object
            with temporary_object(export_obj, export_obj_name) as obj:
                # Apply modifiers before setup bakes the transform, so they
                # evaluate in the object's own local space, as in the viewport.
                self._apply_modifiers(obj, original_obj.name, scene_props)
                (export_obj_name, base_name, export_scale) = setup_export_object(
                    obj, original_obj.name, scene_props
                )

                if scene_props.mesh_export_tri:
                    triangulate_mesh(
                        obj,
                        scene_props.mesh_export_tri_method,
                        scene_props.mesh_export_keep_normals,
                    )

                # Handle attachment empties (only for FBX and glTF)
                include_empties = False
                if scene_props.mesh_export_format in ("FBX", "GLTF"):
                    # Get attachment empties from original object
                    attachment_empties = get_attachment_empties(
                        original_obj, scene_props
                    )
                    convention = resolve_naming(scene_props)[2]

                    # Copy each attachment empty and parent to export object
                    for empty in attachment_empties:
                        empty_copy = copy_empty_for_export(
                            empty, obj, context, convention,
                            source_obj=original_obj,
                        )
                        temp_empties.append(empty_copy)

                    # Create slot empties if enabled
                    slot_empties = create_slot_empties(
                        original_obj, scene_props, context
                    )
                    for slot_empty in slot_empties:
                        # Parent slot empties to export object
                        attach_export_child(
                            slot_empty, obj, original_obj,
                            slot_empty.matrix_world.copy(),
                        )
                        temp_empties.append(slot_empty)

                    include_empties = len(temp_empties) > 0

                    # Copy each collision mesh and parent to the export object
                    collisions = get_collision_meshes(original_obj, scene_props)
                    for idx, (collision_obj, shape) in enumerate(collisions):
                        collision_copy = copy_collision_for_export(
                            collision_obj,
                            obj,
                            base_name,
                            shape,
                            idx,
                            context,
                            scene_props,
                            source_obj=original_obj,
                        )
                        temp_collisions.append(collision_copy)

                file_path = os.path.join(export_base_path, base_name)
                # Pass empties/collisions as extra objects so they're selected
                # alongside the mesh (temp_selection_context selects exactly these).
                extra_objects = temp_empties + temp_collisions
                export_object(
                    obj,
                    file_path,
                    scene_props,
                    export_scale,
                    include_empties=include_empties,
                    extra_objects=extra_objects,
                )
                return 1, []

        except Exception as e:
            return 0, [(original_obj.name, describe_error(e))]
        finally:
            # Cleanup temporary empties
            for temp_empty in temp_empties:
                cleanup_object(
                    temp_empty, temp_empty.name if temp_empty else "temp_empty"
                )
            # Cleanup temporary collision copies
            for temp_collision in temp_collisions:
                cleanup_object(
                    temp_collision,
                    temp_collision.name if temp_collision else "temp_collision",
                )
            # Cleanup temp metaball mesh if exists
            if temp_metaball_mesh:
                cleanup_object(temp_metaball_mesh, "temp_metaball_mesh")

    def _process_batch_gltf_export(
        self,
        objects_to_export,
        context,
        scene_props,
        export_base_path,
        override_name=None,
    ):
        """Process batch glTF export - combine all objects into single file.

        Creates copies of all objects, processes them (modifiers, triangulation, LODs),
        then exports everything as a single glTF file. Uses collection name, first
        object's name, or user-specified name for the batch filename.

        Args:
            objects_to_export: List of original objects to export
            context: Blender context
            scene_props: Export settings from scene properties
            export_base_path: Directory path for export
            override_name: Optional user-specified name from dialog

        Returns:
            tuple: (success_count, failed_list)
        """
        # Track all processed objects and temporary resources
        processed_objects = []  # Objects to include in final export
        temp_objects = []  # All temporary objects for cleanup
        temp_metaball_meshes = []  # Temporary metaball meshes
        temp_empties = []  # Temporary empties for cleanup
        failed_objects = []
        batch_export_scale = (
            1.0  # Track scale from first object (all use same scene_props)
        )
        has_empties = False  # Track whether we have any empties to export

        try:
            convention = resolve_naming(scene_props)[2]

            # Process each object
            for idx, original_obj in enumerate(objects_to_export):
                try:

                    # Create export copy
                    export_obj, temp_metaball_mesh = create_export_copy(
                        original_obj, context
                    )
                    if temp_metaball_mesh:
                        temp_metaball_meshes.append(temp_metaball_mesh)

                    # Apply modifiers before setup bakes the transform, so they
                    # evaluate in the object's own local space, as in the viewport.
                    self._apply_modifiers(export_obj, original_obj.name, scene_props)

                    # Process the base object (LOD0 or single export)
                    # Skip zero location for batch to preserve spatial relationships
                    (export_obj_name, base_name, export_scale) = setup_export_object(
                        export_obj,
                        original_obj.name,
                        scene_props,
                        skip_zero_location=True,
                    )

                    # Track scale from first object
                    # (all objects use same scene_props settings)
                    if idx == 0:
                        batch_export_scale = export_scale

                    # Triangulate if needed
                    if scene_props.mesh_export_tri:
                        triangulate_mesh(
                            export_obj,
                            scene_props.mesh_export_tri_method,
                            scene_props.mesh_export_keep_normals,
                        )

                    # Add to processed list and track for cleanup
                    processed_objects.append(export_obj)
                    temp_objects.append(export_obj)

                    # Handle attachment empties - copy and parent to export object
                    attachment_empties = get_attachment_empties(
                        original_obj, scene_props
                    )
                    for empty in attachment_empties:
                        empty_copy = copy_empty_for_export(
                            empty, export_obj, context, convention,
                            source_obj=original_obj,
                        )
                        temp_empties.append(empty_copy)
                        processed_objects.append(
                            empty_copy
                        )  # Include in export selection
                        has_empties = True

                    # Create slot empties if enabled - parent to export object
                    slot_empties = create_slot_empties(
                        original_obj, scene_props, context
                    )
                    for slot_empty in slot_empties:
                        attach_export_child(
                            slot_empty, export_obj, original_obj,
                            slot_empty.matrix_world.copy(),
                        )
                        temp_empties.append(slot_empty)
                        processed_objects.append(
                            slot_empty
                        )  # Include in export selection
                        has_empties = True

                    # Handle collision meshes - copy and parent to export object
                    collisions = get_collision_meshes(original_obj, scene_props)
                    for idx, (collision_obj, shape) in enumerate(collisions):
                        collision_copy = copy_collision_for_export(
                            collision_obj,
                            export_obj,
                            base_name,
                            shape,
                            idx,
                            context,
                            scene_props,
                            source_obj=original_obj,
                        )
                        temp_objects.append(collision_copy)
                        processed_objects.append(
                            collision_copy
                        )  # Include in export selection

                    # Handle LOD generation if enabled
                    if scene_props.mesh_export_lod:
                        lod_count = scene_props.mesh_export_lod_count

                        # Get LOD ratios
                        lod_ratios = [
                            scene_props.mesh_export_lod_ratio_01,
                            scene_props.mesh_export_lod_ratio_02,
                            scene_props.mesh_export_lod_ratio_03,
                            scene_props.mesh_export_lod_ratio_04,
                        ]

                        # Generate LODs using progressive building
                        base_lod_obj = export_obj
                        previous_ratio = 1.0

                        for lod_level in range(1, lod_count + 1):
                            try:
                                target_ratio = lod_ratios[lod_level - 1]

                                # Create LOD copy from previous LOD
                                lod_obj = base_lod_obj.copy()
                                lod_obj.data = base_lod_obj.data.copy()
                                context.collection.objects.link(lod_obj)
                                temp_objects.append(lod_obj)

                                # Rename for current LOD
                                rename_lod_object(lod_obj, base_name, lod_level)

                                # Calculate progressive ratio
                                if previous_ratio > 0:
                                    progressive_ratio = target_ratio / previous_ratio
                                else:
                                    progressive_ratio = target_ratio


                                # Apply decimation
                                apply_decimate_modifier(
                                    lod_obj,
                                    progressive_ratio,
                                    scene_props.mesh_export_lod_type,
                                    scene_props.mesh_export_lod_symmetry_axis,
                                    scene_props.mesh_export_lod_symmetry,
                                )

                                # Add to processed list
                                processed_objects.append(lod_obj)
                                base_lod_obj = lod_obj
                                previous_ratio = target_ratio

                            except (
                                ReferenceError,
                                RuntimeError,
                                AttributeError,
                                ValueError,
                            ) as lod_e:
                                # Continue with other objects even if
                                # LOD generation fails
                                self._warnings.append(
                                    f"'{original_obj.name}': LOD{lod_level:02d} was "
                                    f"not generated ({describe_error(lod_e)})"
                                )


                except Exception as obj_e:
                    failed_objects.append((original_obj.name, describe_error(obj_e)))
                    # Continue processing other objects

            # Check if we have any objects to export
            if not processed_objects:
                return 0, failed_objects

            # Determine batch filename (with optional user override)
            batch_filename = get_batch_export_filename(
                objects_to_export, scene_props, override_name
            )
            file_path = os.path.join(export_base_path, batch_filename)

            # Select all processed objects for export

            # Deselect all first
            for obj in context.scene.objects:
                obj.select_set(False)

            # Select all processed objects (meshes and empties)
            for obj in processed_objects:
                obj.select_set(True)

            # Set one as active (required for export) - use first mesh object
            mesh_objects = [obj for obj in processed_objects if obj.type == "MESH"]
            if mesh_objects:
                context.view_layer.objects.active = mesh_objects[0]
            elif processed_objects:
                context.view_layer.objects.active = processed_objects[0]

            # Export all selected objects as single file
            # For glTF/USD, scale is already applied to obj.scale
            # (batch_export_scale will be 1.0). For other formats,
            # batch_export_scale contains the actual scale to pass to the
            # exporter. use_existing_selection=True tells export_object to
            # use the selection we set up above
            export_object(
                mesh_objects[0] if mesh_objects else processed_objects[0],
                file_path,
                scene_props,
                export_scale=batch_export_scale,
                use_existing_selection=True,
                include_empties=has_empties,
            )
            # Count as 1 successful export (the batch file)
            return 1, failed_objects

        except Exception as e:
            reason = describe_error(e)
            return 0, [(obj.name, reason) for obj in objects_to_export]

        finally:
            # Cleanup all temporary objects (includes mesh copies)
            for temp_obj in temp_objects:
                cleanup_object(temp_obj, temp_obj.name if temp_obj else "temp_object")

            # Cleanup temporary empties
            for temp_empty in temp_empties:
                cleanup_object(
                    temp_empty, temp_empty.name if temp_empty else "temp_empty"
                )

            # Cleanup temp metaball meshes
            for temp_mesh in temp_metaball_meshes:
                cleanup_object(temp_mesh, "temp_metaball_mesh")

            # Memory cleanup for large batch exports
            if len(objects_to_export) > 5 or any(
                obj.type == "MESH"
                and len(obj.data.polygons if obj.data else []) > LARGE_MESH_THRESHOLD
                for obj in objects_to_export
            ):
                MemoryManager.request_cleanup()

    def _apply_modifiers(self, obj, source_name, scene_props):
        """Apply modifiers to an export copy, noting any that cannot be applied."""
        failed = apply_mesh_modifiers(obj, scene_props.mesh_export_apply_modifiers)
        for modifier_name, reason in failed:
            self._warnings.append(
                f"'{source_name}': modifier '{modifier_name}' was not applied "
                f"({reason})"
            )

    def _check_filename_clashes(self, objects_to_export, scene_props):
        """Refuse an export in which two objects would write the same file.

        Naming conventions can map different object names to one filename
        ("My Mesh" and "my_mesh" under the Godot convention), and the second
        export would silently overwrite the first.

        Raises:
            ValidationError: If two objects resolve to the same filename.
        """
        # Compared without case: Windows and macOS filesystems ignore it.
        names_by_file = {}
        for obj in objects_to_export:
            base_name = resolve_export_base_name(obj.name, scene_props)
            names_by_file.setdefault(base_name.casefold(), (base_name, []))[1].append(
                obj.name
            )

        clashes = [
            (base_name, names)
            for base_name, names in names_by_file.values()
            if len(names) > 1
        ]
        if not clashes:
            return

        base_name, names = clashes[0]
        quoted = " and ".join(f"'{name}'" for name in names[:3])
        if len(names) > 3:
            quoted += f" (and {len(names) - 3} more)"
        message = (
            f"{quoted} would each export as '{base_name}' and overwrite one "
            f"another. Rename them so each has its own filename."
        )
        if len(clashes) > 1:
            message += f" {len(clashes) - 1} other filename(s) clash too."
        raise ValidationError(message)

    def _generate_export_report(
        self, successful_exports, failed_exports, elapsed_time, warning_count=0
    ):
        """Generate final export report message.

        Args:
            successful_exports: Number of files written
            failed_exports: List of (object_name, reason) tuples
            elapsed_time: Seconds the export took
            warning_count: Number of warnings raised along the way

        Returns:
            tuple: (message, report_type, overall_success)
        """
        overall_success = len(failed_exports) == 0
        message = (
            f"Export finished in {elapsed_time:.2f}s. "
            f"Exported {successful_exports} files."
        )

        if failed_exports:
            unique_fails = sorted(set(name for name, _ in failed_exports))
            message += (
                f" Failed: {len(unique_fails)} object(s) "
                f"({', '.join(unique_fails[:5])}"
                f"{'...' if len(unique_fails) > 5 else ''})."
            )

        if warning_count:
            message += f" {warning_count} warning(s)."

        if failed_exports or warning_count:
            message += " See the Info editor for details."

        report_type = (
            {"INFO"} if overall_success and not warning_count else {"WARNING"}
        )
        return message, report_type, overall_success

    def execute(self, context):
        """Runs the batch export process."""
        start_time = time.time()
        self._warnings = []

        try:
            # Validate setup
            objects_to_export, export_base_path, hierarchy_mode = (
                self._validate_export_setup(context)
            )
        except ValidationError as e:
            self.report({"WARNING"}, str(e))
            return {"CANCELLED"}
        except ResourceError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        except Exception as e:
            self.report({"ERROR"}, f"Unexpected validation error: {e}")
            return {"CANCELLED"}

        # Initialise tracking
        scene_props = context.scene.mesh_exporter
        wm = context.window_manager
        successful_exports = 0
        failed_exports = []

        # Get total items to process
        total_items = len(objects_to_export)

        # Check for glTF batch mode - export all objects as single file
        # Only applies when we have multiple objects
        is_batch_gltf = (
            scene_props.mesh_export_format == "GLTF"
            and scene_props.mesh_export_gltf_batch_mode == "COMBINE"
            and len(objects_to_export) > 1
            and not hierarchy_mode
        )  # Batch mode incompatible with hierarchy export

        # Every other mode writes one file (or file set) per object
        if not is_batch_gltf:
            try:
                self._check_filename_clashes(objects_to_export, scene_props)
            except ValidationError as e:
                self.report({"WARNING"}, str(e))
                return {"CANCELLED"}

        # The export paths change the selection to drive the exporters, so
        # remember the user's and put it back whatever happens.
        original_active = context.view_layer.objects.active
        original_selected = list(context.selected_objects)

        try:
            if is_batch_gltf:
                # Use the user-specified batch name from the dialog when present.
                # When execute() is called directly (tests, scripting, headless)
                # invoke() never ran, so batch_name is empty - pass None so
                # get_batch_export_filename() auto-detects the default name.
                override_name = self.batch_name.strip() if self.batch_name else None

                wm.progress_begin(0, 100)
                try:
                    wm.progress_update(50)

                    # Process all objects as a batch with user-specified name
                    successful_exports, failed_exports = (
                        self._process_batch_gltf_export(
                            objects_to_export,
                            context,
                            scene_props,
                            export_base_path,
                            override_name,
                        )
                    )

                    # Mark all original objects as exported if successful
                    if successful_exports > 0:
                        failed_names = {name for name, _ in failed_exports}
                        for original_obj in objects_to_export:
                            if original_obj.name not in failed_names:
                                export_indicators.mark_object_as_exported(
                                    original_obj
                                )

                    wm.progress_update(100)

                except KeyboardInterrupt:
                    self.report({"INFO"}, "Export cancelled by user")
                    return {"CANCELLED"}
                except Exception as e:
                    self.report({"ERROR"}, f"Critical batch export error: {e}")
                    return {"CANCELLED"}
                finally:
                    wm.progress_end()
                    MemoryManager.cleanup_if_pending()

            else:
                # Standard per-object export
                wm.progress_begin(0, total_items)
                try:
                    # Process each object
                    for index, original_obj in enumerate(objects_to_export):
                        wm.progress_update(index + 1)

                        try:
                            # Hierarchy mode, regular LOD, or single export
                            if hierarchy_mode:
                                process = self._process_object_hierarchy_export
                            elif scene_props.mesh_export_lod:
                                process = self._process_lod_export
                            else:
                                process = self._process_single_export
                            success_count, failures = process(
                                original_obj, context, scene_props, export_base_path
                            )

                            # Update tracking
                            successful_exports += success_count
                            failed_exports.extend(failures)

                            # Mark object if successful
                            if not failures:
                                export_indicators.mark_object_as_exported(
                                    original_obj
                                )

                        except Exception as e:
                            failed_exports.append(
                                (original_obj.name, describe_error(e))
                            )

                except KeyboardInterrupt:
                    self.report({"INFO"}, "Export cancelled by user")
                    return {"CANCELLED"}
                except Exception as e:
                    self.report({"ERROR"}, f"Critical export error: {e}")
                    return {"CANCELLED"}
                finally:
                    wm.progress_end()
                    # Ensure any pending memory cleanup is performed
                    MemoryManager.cleanup_if_pending()
        finally:
            restore_selection(context, original_active, original_selected)

        # Report each failure and warning with its reason, then the summary
        # last so it is the message left showing in the status bar.
        for name, reason in failed_exports[:MAX_REPORTED_ISSUES]:
            self.report({"WARNING"}, f"Export failed for '{name}': {reason}")
        for warning in self._warnings[:MAX_REPORTED_ISSUES]:
            self.report({"WARNING"}, warning)

        elapsed_time = time.time() - start_time
        message, report_type, overall_success = self._generate_export_report(
            successful_exports, failed_exports, elapsed_time, len(self._warnings)
        )

        self.report(report_type, message)

        # Trigger viewport redraw
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                area.tag_redraw()

        return {"FINISHED"}


class OBJECT_OT_select_by_name(Operator):
    """Selects and focuses on the specified object."""

    bl_idname = "object.select_by_name"
    bl_label = "Select Object by Name"
    bl_description = "Selects and focuses on the specified object"
    bl_options = {"REGISTER", "INTERNAL"}

    # Correct the property definition using annotation
    object_name: StringProperty()

    def execute(self, context):
        """Executes the selection using direct API."""
        # Access the property using self.object_name
        target_obj = bpy.data.objects.get(self.object_name)
        if not target_obj:
            return {"CANCELLED"}

        # Deselect all objects directly
        for obj in context.scene.objects:
            if obj.select_get():
                obj.select_set(False)

        # Select target and make it active
        target_obj.select_set(True)
        context.view_layer.objects.active = target_obj

        return {"FINISHED"}


class MESH_OT_save_export_preset(Operator):
    """Save current export settings as a preset."""

    bl_idname = "mesh.save_export_preset"
    bl_label = "Save Preset"
    bl_description = "Create new preset from current export settings and give it a name"
    bl_options = {"REGISTER", "UNDO"}

    # Property for preset name with annotation
    preset_name: StringProperty(
        name="Preset Name",
        description="Name for the preset",
        default="",
        maxlen=MAX_PRESET_NAME_LENGTH,
    )

    def invoke(self, context, event):
        """Show dialog to enter preset name."""
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        """Draw the dialog UI."""
        layout = self.layout
        layout.prop(self, "preset_name")

    def execute(self, context):
        """Save the preset to a JSON file."""
        settings = context.scene.mesh_exporter

        # Validate preset name
        try:
            validate_preset_name(self.preset_name)
        except ValidationError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}

        # Get preset directory
        try:
            preset_dir = get_preset_directory()
        except ResourceError as e:
            self.report({"ERROR"}, f"Cannot access preset directory: {e}")
            return {"CANCELLED"}

        # Build file path
        filename = self.preset_name + PRESET_FILE_EXTENSION
        filepath = os.path.join(preset_dir, filename)

        # Check if file already exists
        if os.path.exists(filepath):
            self.report(
                {"WARNING"},
                f"Preset '{self.preset_name}' already exists and will be overwritten",
            )

        # Serialise settings to dict
        try:
            settings_data = serialise_settings_to_dict(settings)
        except Exception as e:
            self.report({"ERROR"}, f"Failed to serialise settings: {e}")
            return {"CANCELLED"}

        # Create preset data with metadata (new format)
        import datetime

        preset_data = {
            "metadata": {
                "description": "",  # User can add description later
                "created": datetime.datetime.now().isoformat(),
                "modified": datetime.datetime.now().isoformat(),
                "is_builtin": False,
            },
            "settings": settings_data,
        }

        # Write to JSON file
        try:
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(preset_data, f, indent=2, sort_keys=True)
        except (OSError, IOError) as e:
            self.report({"ERROR"}, f"Failed to save preset file: {e}")
            return {"CANCELLED"}

        # Refresh the preset enum cache FIRST (before setting selector)
        from . import properties

        properties.refresh_preset_items_cache()

        # Update current preset properties
        settings.mesh_export_current_preset = self.preset_name
        settings.mesh_export_preset_is_builtin = False  # User-created preset
        settings.mesh_export_preset_selector = (
            self.preset_name
        )  # Sync selector (now safe)

        self.report({"INFO"}, f"Preset '{self.preset_name}' saved successfully")
        return {"FINISHED"}


class MESH_OT_load_export_preset(Operator):
    """Load export settings from a preset."""

    bl_idname = "mesh.load_export_preset"
    bl_label = "Load Preset"
    bl_description = "Load export settings from a saved preset"
    bl_options = {"REGISTER", "UNDO"}

    # Property for preset name with annotation
    preset_name: StringProperty(
        name="Preset Name", description="Name of the preset to load", default=""
    )

    def execute(self, context):
        """Load the preset from a JSON file."""
        settings = context.scene.mesh_exporter

        if not self.preset_name:
            self.report({"ERROR"}, "No preset name specified")
            return {"CANCELLED"}

        # Read the preset afresh, in case its file was edited by hand
        clear_preset_settings_cache()
        try:
            settings_data = read_preset_settings(self.preset_name)
        except ResourceError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}

        # Deserialise settings from dict
        try:
            deserialise_settings_from_dict(settings, settings_data)
        except Exception as e:
            self.report({"ERROR"}, f"Failed to apply preset settings: {e}")
            return {"CANCELLED"}

        # Update current preset properties
        settings.mesh_export_current_preset = self.preset_name
        settings.mesh_export_preset_is_builtin = builtin_presets.is_builtin_preset(
            self.preset_name
        )
        settings.mesh_export_preset_selector = self.preset_name  # Sync selector

        # Refresh the preset enum cache
        from . import properties

        properties.refresh_preset_items_cache()

        self.report({"INFO"}, f"Preset '{self.preset_name}' loaded successfully")
        return {"FINISHED"}


class MESH_OT_delete_export_preset(Operator):
    """Delete a saved preset."""

    bl_idname = "mesh.delete_export_preset"
    bl_label = "Delete Preset"
    bl_description = "Delete a saved export preset"
    bl_options = {"REGISTER", "UNDO"}

    # Property for preset name with annotation
    preset_name: StringProperty(
        name="Preset Name", description="Name of the preset to delete", default=""
    )

    def invoke(self, context, event):
        """Show confirmation dialog."""
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        """Delete the preset file."""
        settings = context.scene.mesh_exporter

        if not self.preset_name:
            self.report({"ERROR"}, "No preset name specified")
            return {"CANCELLED"}

        # Prevent deletion of built-in presets
        if builtin_presets.is_builtin_preset(self.preset_name):
            self.report(
                {"ERROR"},
                f"Cannot delete built-in preset '{self.preset_name}'. "
                f"Use 'Reset to Default' instead.",
            )
            return {"CANCELLED"}

        # Get preset directory
        try:
            preset_dir = get_preset_directory()
        except ResourceError as e:
            self.report({"ERROR"}, f"Cannot access preset directory: {e}")
            return {"CANCELLED"}

        # Build file path
        filename = self.preset_name + PRESET_FILE_EXTENSION
        filepath = os.path.join(preset_dir, filename)

        # Check if file exists
        if not os.path.exists(filepath):
            self.report({"ERROR"}, f"Preset '{self.preset_name}' not found")
            return {"CANCELLED"}

        # Delete file
        try:
            os.remove(filepath)
        except OSError as e:
            self.report({"ERROR"}, f"Failed to delete preset file: {e}")
            return {"CANCELLED"}

        # Refresh the preset enum cache FIRST (removes deleted preset from enum)
        from . import properties

        properties.refresh_preset_items_cache()

        # Clear current preset if it was the deleted one
        if settings.mesh_export_current_preset == self.preset_name:
            settings.mesh_export_current_preset = ""
            settings.mesh_export_preset_is_builtin = False
            # Get first available preset from refreshed cache for selector
            all_presets = get_all_preset_names()
            if all_presets:
                settings.mesh_export_preset_selector = all_presets[0]
            # Note: If no presets available, 'NONE' will be the only option

        self.report({"INFO"}, f"Preset '{self.preset_name}' deleted successfully")
        return {"FINISHED"}


class MESH_OT_update_current_preset(Operator):
    """Update the current preset with current settings (quick save)."""

    bl_idname = "mesh.update_current_preset"
    bl_label = "Save"
    bl_description = "Update current preset with current settings"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        """Update the current preset file with current settings."""
        settings = context.scene.mesh_exporter

        # Check if there's a current preset
        if not settings.mesh_export_current_preset:
            self.report(
                {"ERROR"},
                "No preset currently loaded. Use 'Save As...' to create a new preset",
            )
            return {"CANCELLED"}

        preset_name = settings.mesh_export_current_preset

        # Get preset directory
        try:
            preset_dir = get_preset_directory()
        except ResourceError as e:
            self.report({"ERROR"}, f"Cannot access preset directory: {e}")
            return {"CANCELLED"}

        # Build file path
        filename = preset_name + PRESET_FILE_EXTENSION
        filepath = os.path.join(preset_dir, filename)

        # Check if file exists
        if not os.path.exists(filepath):
            self.report({"ERROR"}, f"Preset file '{preset_name}' not found")
            return {"CANCELLED"}

        # Serialise settings
        try:
            settings_data = serialise_settings_to_dict(settings)
        except Exception as e:
            self.report({"ERROR"}, f"Failed to serialise settings: {e}")
            return {"CANCELLED"}

        # Read existing file to preserve metadata
        import datetime

        metadata = {
            "description": "",
            "created": datetime.datetime.now().isoformat(),
            "modified": datetime.datetime.now().isoformat(),
            "is_builtin": settings.mesh_export_preset_is_builtin,
        }

        try:
            with open(filepath, "r", encoding="utf-8") as f:
                existing_data = json.load(f)
                if "metadata" in existing_data:
                    # Preserve existing metadata but update modified time
                    metadata = existing_data["metadata"]
                    metadata["modified"] = datetime.datetime.now().isoformat()
        except (OSError, IOError, json.JSONDecodeError):
            # If can't read, use defaults
            pass

        # Create updated preset data
        preset_data = {"metadata": metadata, "settings": settings_data}

        # Write to file
        try:
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(preset_data, f, indent=2, sort_keys=True)
        except (OSError, IOError) as e:
            self.report({"ERROR"}, f"Failed to update preset file: {e}")
            return {"CANCELLED"}

        # Refresh the preset enum cache (in case description changed)
        from . import properties

        properties.refresh_preset_items_cache()

        self.report({"INFO"}, f"Preset '{preset_name}' updated successfully")
        return {"FINISHED"}


class MESH_OT_rename_preset(Operator):
    """Rename the current preset."""

    bl_idname = "mesh.rename_preset"
    bl_label = "Rename Preset"
    bl_description = "Rename the current preset"
    bl_options = {"REGISTER", "UNDO"}

    # Property for new preset name
    new_name: StringProperty(
        name="New Name",
        description="New name for the preset",
        default="",
        maxlen=MAX_PRESET_NAME_LENGTH,
    )

    def invoke(self, context, event):
        """Show dialog to enter new name."""
        settings = context.scene.mesh_exporter

        # Check if there's a current preset
        if not settings.mesh_export_current_preset:
            self.report({"ERROR"}, "No preset currently loaded")
            return {"CANCELLED"}

        # Prevent renaming built-in presets
        if settings.mesh_export_preset_is_builtin:
            self.report({"ERROR"}, "Cannot rename built-in presets")
            return {"CANCELLED"}

        # Set default to current name
        self.new_name = settings.mesh_export_current_preset

        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        """Draw the dialog UI."""
        layout = self.layout
        layout.prop(self, "new_name")

    def execute(self, context):
        """Rename the preset file."""
        settings = context.scene.mesh_exporter
        old_name = settings.mesh_export_current_preset

        # Validate new name
        try:
            validate_preset_name(self.new_name)
        except ValidationError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}

        # Check if new name is same as old
        if self.new_name == old_name:
            self.report({"INFO"}, "Preset name unchanged")
            return {"CANCELLED"}

        # Prevent renaming to a built-in preset name
        if builtin_presets.is_builtin_preset(self.new_name):
            self.report({"ERROR"}, f"Cannot use built-in preset name '{self.new_name}'")
            return {"CANCELLED"}

        # Get preset directory
        try:
            preset_dir = get_preset_directory()
        except ResourceError as e:
            self.report({"ERROR"}, f"Cannot access preset directory: {e}")
            return {"CANCELLED"}

        old_filepath = os.path.join(preset_dir, old_name + PRESET_FILE_EXTENSION)
        new_filepath = os.path.join(preset_dir, self.new_name + PRESET_FILE_EXTENSION)

        # Check if old file exists
        if not os.path.exists(old_filepath):
            self.report({"ERROR"}, f"Preset '{old_name}' not found")
            return {"CANCELLED"}

        # Check if new name already exists
        if os.path.exists(new_filepath):
            self.report({"ERROR"}, f"Preset '{self.new_name}' already exists")
            return {"CANCELLED"}

        # Rename file
        try:
            os.rename(old_filepath, new_filepath)
        except OSError as e:
            self.report({"ERROR"}, f"Failed to rename preset: {e}")
            return {"CANCELLED"}

        # Refresh the preset enum cache FIRST (before setting selector)
        from . import properties

        properties.refresh_preset_items_cache()

        # Update current preset name
        settings.mesh_export_current_preset = self.new_name
        settings.mesh_export_preset_selector = self.new_name  # Sync selector (now safe)

        self.report({"INFO"}, f"Preset renamed to '{self.new_name}'")
        return {"FINISHED"}


class MESH_OT_reset_preset_to_default(Operator):
    """Reset a built-in preset to factory default settings."""

    bl_idname = "mesh.reset_preset_to_default"
    bl_label = "Reset to Default"
    bl_description = "Reset this built-in preset to factory default settings"
    bl_options = {"REGISTER", "UNDO"}

    def invoke(self, context, event):
        """Show confirmation dialog."""
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        """Reset the built-in preset to factory defaults."""
        settings = context.scene.mesh_exporter

        # Check if there's a current preset
        if not settings.mesh_export_current_preset:
            self.report({"ERROR"}, "No preset currently loaded")
            return {"CANCELLED"}

        preset_name = settings.mesh_export_current_preset

        # Check if it's a built-in preset
        if not settings.mesh_export_preset_is_builtin:
            self.report({"ERROR"}, f"'{preset_name}' is not a built-in preset")
            return {"CANCELLED"}

        # Reset to factory defaults
        try:
            reset_preset_to_builtin(preset_name)
        except ValidationError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        except ResourceError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}

        # Reload the preset
        try:
            clear_preset_settings_cache()
            deserialise_settings_from_dict(
                settings, read_preset_settings(preset_name)
            )

        except Exception as e:
            self.report({"WARNING"}, f"Preset reset but failed to reload: {e}")

        # Refresh the preset enum cache (in case description changed)
        from . import properties

        properties.refresh_preset_items_cache()

        self.report({"INFO"}, f"Preset '{preset_name}' reset to factory defaults")
        return {"FINISHED"}


# --- Registration ---
classes = (
    MESH_OT_batch_export,
    OBJECT_OT_select_by_name,
    MESH_OT_save_export_preset,
    MESH_OT_load_export_preset,
    MESH_OT_delete_export_preset,
    MESH_OT_update_current_preset,
    MESH_OT_rename_preset,
    MESH_OT_reset_preset_to_default,
)


def register():
    """Registers operator classes."""
    for cls in classes:
        try:
            bpy.utils.register_class(cls)
        except ValueError:
            pass  # Already registered


def unregister():
    """Unregisters operator classes."""
    for cls in reversed(classes):
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            pass  # Already unregistered
