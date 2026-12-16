"""Choose palette colours when edited art uses colours outside a palette.

The planner only rewrites palette *colours*, never tile indices. Existing tiles
keep their indices, so a replaced slot recolours every tile that uses it, as
asked by the intelligent colour-selection policy.
"""

from __future__ import annotations

import colorsys
from collections import Counter
from dataclasses import dataclass

from .tileset import TilesetPair

RGB = tuple[int, int, int]
PALETTE_SLOTS = 15


@dataclass
class PalettePlan:
    bank: int
    colors: list[RGB]
    replaced_slots: list[int]
    substitutions: list[tuple[RGB, RGB]]
    protected_slots: list[int]


def _distance(a: RGB, b: RGB) -> int:
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2


def _hue_family(color: RGB) -> int:
    r, g, b = (value / 255.0 for value in color)
    hue, saturation, value = colorsys.rgb_to_hsv(r, g, b)
    if saturation < 0.12 or value < 0.06:
        return 12
    return min(11, int(hue * 12))


def _slot_usage(pair: TilesetPair, bank: int) -> list[int]:
    usage = [0] * 16
    for tileset in (pair.primary, pair.secondary):
        for metatile in tileset.metatiles:
            for entry in metatile:
                if entry.palette != bank:
                    continue
                pattern = tileset.pattern_at(entry.tile_index)
                for value in pattern:
                    usage[value & 0x0F] += 1
    return usage


def _representatives(desired: Counter[RGB], limit: int) -> list[RGB]:
    """Picks at most ``limit`` colours, keeping one per hue family first."""
    representatives: list[RGB] = []
    seen: set[RGB] = set()
    by_family: dict[int, list[tuple[RGB, int]]] = {}
    for color, count in desired.items():
        by_family.setdefault(_hue_family(color), []).append((color, count))
    families = sorted(
        by_family.items(),
        key=lambda item: -sum(count for _color, count in item[1]),
    )
    for _family, entries in families:
        color, _count = max(entries, key=lambda item: item[1])
        representatives.append(color)
        seen.add(color)
        if len(representatives) >= limit:
            return representatives
    for color, _count in desired.most_common():
        if color in seen:
            continue
        representatives.append(color)
        seen.add(color)
        if len(representatives) >= limit:
            break
    return representatives


def _representatives_by_usage(usage: Counter[RGB], limit: int) -> list[RGB]:
    """Picks the most used colours by total map + edit pixel usage."""
    if not usage:
        return []
    return [
        color
        for color, _count in sorted(
            usage.items(), key=lambda item: (-item[1], item[0])
        )[:limit]
    ]


def build_index_remap(old_palette: list[RGB], new_palette: list[RGB]) -> dict[int, int]:
    """Maps each old index to the closest new colour, preferring its hue family."""
    mapping = {0: 0}
    for old_index in range(1, 16):
        old_color = old_palette[old_index]
        family = _hue_family(old_color)
        candidates = [
            new_index
            for new_index in range(1, 16)
            if _hue_family(new_palette[new_index]) == family
        ]
        if not candidates:
            candidates = list(range(1, 16))
        mapping[old_index] = min(
            candidates,
            key=lambda new_index: _distance(old_color, new_palette[new_index]),
        )
    return mapping


def plan_bank_colors(
    pair: TilesetPair,
    bank: int,
    desired: Counter[RGB],
    mode: str,
    old_usage: Counter[RGB] | None = None,
    locked_colors: set[RGB] | None = None,
) -> PalettePlan:
    palette = list(pair.palette_for(bank)[:16])
    locked = set(locked_colors or ())
    usage = _slot_usage(pair, bank)
    existing = palette[1:16]
    exact = {
        color: index + 1 for index, color in enumerate(existing) if color in desired
    }
    missing = Counter(
        {color: count for color, count in desired.items() if color not in exact}
    )
    if not missing and old_usage is None:
        return PalettePlan(bank, palette, [], [], [])

    replaceable = list(range(1, 16))
    protected: list[int] = []
    if mode == "smart" and old_usage is not None:
        combined = Counter(old_usage)
        combined.update(desired)
        representatives = _representatives_by_usage(combined, PALETTE_SLOTS)
        selected: list[RGB] = []
        for color in representatives:
            if color not in selected:
                selected.append(color)
        for color, _count in combined.most_common():
            if len(selected) >= PALETTE_SLOTS:
                break
            if color not in selected:
                selected.append(color)
        def force_color(color: RGB, protected: set[RGB]) -> bool:
            if color in selected:
                return True
            if len(selected) < PALETTE_SLOTS:
                selected.append(color)
                return True
            candidates = [
                index
                for index, chosen in enumerate(selected)
                if chosen not in locked and chosen not in protected
            ]
            if not candidates:
                return False
            replace_index = min(
                candidates,
                key=lambda index: (combined.get(selected[index], 0), selected[index]),
            )
            selected[replace_index] = color
            return True

        forced_protected: set[RGB] = set()
        # A genuinely new hue family is added even if its usage is small,
        # but if the family already exists in the palette the new colour
        # must compete using the global usage counts like every other colour.
        existing_families = {_hue_family(color) for color in existing}
        for color, _count in sorted(
            desired.items(), key=lambda item: (-item[1], item[0])
        ):
            if color in exact or color in selected:
                continue
            if _hue_family(color) in existing_families:
                continue
            if force_color(color, set()):
                forced_protected.add(color)
        # Exact colours shared with another palette bank must stay exact in
        # this bank too. Otherwise the same source colour can be preserved in
        # one palette and approximated to a different shade in another,
        # creating visible seams between adjacent metatiles.
        for color, _count in sorted(
            desired.items(), key=lambda item: (-item[1], item[0])
        ):
            if color not in locked or color in selected:
                continue
            if force_color(color, forced_protected):
                forced_protected.add(color)
        while len(selected) < PALETTE_SLOTS:
            selected.append(selected[-1] if selected else palette[1])

        # Keep colours that already lived in the palette at their original
        # slots. This avoids needlessly reordering palette indices (which
        # would recolour every tile referencing those slots).
        new_palette = list(palette)
        color_to_slot: dict[RGB, int] = {}
        for slot in range(1, 16):
            color = palette[slot]
            if color in selected and color not in color_to_slot:
                color_to_slot[color] = slot
        kept_slots = set(color_to_slot.values())
        new_colors = [color for color in selected if color not in color_to_slot]
        free_slots = [slot for slot in range(1, 16) if slot not in kept_slots]
        free_slots.sort(
            key=lambda slot: (
                old_usage.get(palette[slot], 0),
                usage[slot],
                slot,
            )
        )
        for color in new_colors:
            if not free_slots:
                break
            slot = free_slots.pop(0)
            new_palette[slot] = color
            color_to_slot[color] = slot

        replaced_slots = [
            slot for slot in range(1, 16) if new_palette[slot] != palette[slot]
        ]
        selected_final = new_palette[1:16]
        selected_set = set(selected_final)
        substitutions: list[tuple[RGB, RGB]] = []
        for color in desired:
            if color in selected_set:
                continue
            nearest = min(
                selected_final,
                key=lambda candidate: _distance(color, candidate),
            )
            substitutions.append((color, nearest))
        return PalettePlan(
            bank,
            new_palette,
            replaced_slots,
            substitutions,
            protected,
        )

    if mode == "smart":
        family_slots: dict[int, list[int]] = {}
        total_usage = sum(usage[1:16]) or 1
        for slot in range(1, 16):
            family = _hue_family(palette[slot])
            family_slots.setdefault(family, []).append(slot)
        for slots in family_slots.values():
            slots.sort(key=lambda slot: usage[slot], reverse=True)
            if slots and usage[slots[0]] / total_usage >= 0.005:
                protected.append(slots[0])
        replaceable = [slot for slot in replaceable if slot not in protected]
        replaceable.sort(key=lambda slot: (usage[slot], slot))

    limit = len(replaceable)
    representatives = _representatives(missing, limit)
    substitutions: list[tuple[RGB, RGB]] = []

    if mode == "replace":
        representatives = _representatives(desired, PALETTE_SLOTS)
        for color, _count in sorted(
            desired.items(), key=lambda item: (-item[1], item[0])
        ):
            if color not in locked or color in representatives:
                continue
            if len(representatives) < PALETTE_SLOTS:
                representatives.append(color)
                continue
            candidates = [
                index
                for index, chosen in enumerate(representatives)
                if chosen not in locked
            ]
            if not candidates:
                break
            replace_index = min(
                candidates,
                key=lambda index: (
                    desired.get(representatives[index], 0),
                    representatives[index],
                ),
            )
            representatives[replace_index] = color
        exact_slots = set(exact.values())
        replaceable = [slot for slot in range(1, 16) if slot not in exact_slots]
        protected = []

    assigned_slots: list[int] = []
    new_palette = list(palette)
    for color in representatives:
        if color in exact:
            continue
        if not replaceable:
            nearest_slot = min(
                range(1, 16),
                key=lambda slot: _distance(palette[slot], color),
            )
            substitutions.append((color, palette[nearest_slot]))
            continue
        slot = min(
            replaceable,
            key=lambda candidate: (
                usage[candidate],
                _distance(palette[candidate], color),
                candidate,
            ),
        )
        replaceable.remove(slot)
        new_palette[slot] = color
        assigned_slots.append(slot)

    for color, count in missing.most_common():
        if color in representatives:
            continue
        nearest = min(
            range(1, 16),
            key=lambda slot: _distance(new_palette[slot], color),
        )
        substitutions.append((color, new_palette[nearest]))

    return PalettePlan(
        bank=bank,
        colors=new_palette,
        replaced_slots=sorted(assigned_slots),
        substitutions=substitutions,
        protected_slots=protected,
    )


def apply_palette_plan(pair: TilesetPair, plan: PalettePlan) -> None:
    owner, local = pair.palette_owner(plan.bank)
    if owner is None or local >= len(owner.palettes):
        return
    owner.palettes[local] = plan.colors
    owner.dirty_palette_indices.add(local)
    pair.palette_rewrites.append(plan)
