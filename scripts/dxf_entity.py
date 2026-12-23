"""Helpers for entities that ezdxf keeps as raw tags (DXFTagStorage, e.g. AEC_WALL).

ezdxf defines no DXF attributes such as ``layer`` for these types, so ``entity.dxf.layer``
and ``entity.dxf.get("layer", "0")`` both raise ``DXFAttributeError``.
"""
from __future__ import annotations


def is_raw(entity):
    """True for entity types stored as raw tags."""
    return not entity.dxf.is_supported("layer")


def entity_layer(entity):
    """Layer name of any entity; raw ones are read from group code 8 of ``AcDbEntity``.

    Other subclasses may use group code 8 for something else, so they are not searched.
    """
    if not is_raw(entity):
        return entity.dxf.get("layer", "0")
    return raw_properties(entity).get("layer") or "0"


def raw_properties(entity):
    """Common graphic properties (layer, color, linetype, ...) of a raw-tag entity."""
    getter = getattr(entity, "graphic_properties", None)
    return getter() if getter is not None else {}


def raw_numbers(entity):
    """All coordinates and real numbers of a raw-tag entity, in file order.

    Their meaning is unknown; they are only good for telling whether two entities differ.
    """
    numbers = []
    for subclass in entity.xtags.subclasses[1:]:
        for code, value in subclass:
            if 10 <= code <= 59 or 110 <= code <= 149 or 210 <= code <= 239:
                numbers.extend((float(value),) if isinstance(value, (int, float)) else map(float, value))
    return tuple(numbers)
