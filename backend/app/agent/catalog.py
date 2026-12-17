"""What the WhatsApp agent may quote, and how a spec becomes a priced design.

The AI never builds a design or a price. It picks a product id from this
catalogue and reads off sizes; this module builds the same design record the
Configurator would (mirrors frontend/src/lib/designs.js `buildDesign` and
frameless.js `buildFrameless`) and prices it with the existing engine.
Prices are whatever pricing.py / the Inventory table hold today.
"""
import json
from datetime import datetime
from types import SimpleNamespace

# ── Frame (aluminium) — frontend/src/lib/frameCatalog.js FRAME_PRODUCT_GROUPS
FRAME_RATES = {  # FRAME_QUOTE_RATES, GHS per m²
    "slidingDoor": 1900, "slidingWindow": 1900, "projected": 2350,
    "casement": 2350, "fixed": 1900, "swingDoor": 1900, "hingeDoor": 1900,
}
FRAME_PRODUCTS = {
    "trialco-sliding-window": ("Trialco Sliding Window", "trialco", "slidingWindow", 2, "sliding"),
    "trialco-sliding-door": ("Trialco Sliding Door", "trialco", "slidingDoor", 2, "sliding"),
    "ks50-sliding-window": ("KS-50 Sliding Window", "ks50", "slidingWindow", 2, "sliding"),
    "ks50-sliding-door": ("KS-50 Sliding Door", "ks50", "slidingDoor", 2, "sliding"),
    "italian-sliding-window": ("Italian Sliding Window", "italian", "slidingWindow", 2, "sliding"),
    "italian-sliding-door": ("Italian Sliding Door", "italian", "slidingDoor", 2, "sliding"),
    "fdt-casement-window": ("FDT Casement Window", "fdt_casement", "casement", 1, "casement"),
    "fdt-projected-window": ("FDT Projected Window", "fdt_projected", "projected", 1, "awning"),
    "fdt-fixed-window": ("FDT Fixed Window", "fdt_fixed", "fixed", 1, "fixed"),
    "fdt-swing-door": ("FDT Swing Door", "fdt_swing", "swingDoor", 1, "single"),
    "fdt-single-hinge-door": ("FDT Single Hinge Door", "fdt_hinge", "hingeDoor", 1, "single"),
    "fdt-double-hinge-door": ("FDT Double Hinge Door", "fdt_hinge", "hingeDoor", 1, "double"),
}
FRAME_GLASS = {  # FRAME_GLASS_CATALOG code -> label
    "5CF": "5mm plain (clear)", "6CF": "6mm plain (clear)", "8CF": "8mm plain",
    "10CF": "10mm plain", "12CF": "12mm plain",
    "4.4PL": "4mm+4mm plain laminated", "5.5PL": "5mm+5mm plain laminated",
    "3.3BZL": "3mm+3mm bronze laminated",
    "5BR": "5mm blue reflective", "5GR": "5mm green reflective",
    "5BZR": "5mm bronze reflective", "5BR-BLACK": "5mm black reflective",
    "6MBR": "6mm Mexican blue reflective", "5BZT": "5mm bronze tinted",
    "5BT": "5mm deep black glass",
}
FRAME_COLOURS = ("white", "grey", "black", "champagne")

# ── Frameless — frontend/src/lib/frameless.js FL_GROUPS
# id: (name, use, panels, overPanel, glassId default, scene, slideSystem, cornerAfter)
FRAMELESS_PRODUCTS = {
    "fl-h1": ("Single Door + Side Fix", "Shower", ["hinged", "fixed"], False, "temp8", "bathroom", None, -1),
    "fl-h2": ("Door in Middle, Fix Both Sides", "Shower", ["fixed", "hinged", "fixed"], False, "temp8", "bathroom", None, -1),
    "fl-h3": ("Double Hinged Doors", "Shopfront", ["hinged", "hinged"], False, None, "shopfront", None, -1),
    "fl-h4": ("Double Hinged Doors + Fanlight", "Shopfront", ["hinged", "hinged"], True, None, "shopfront", None, -1),
    "fl-h5": ("Double Hinged Doors + Side Fixes", "Shopfront & Shower", ["fixed", "hinged", "hinged", "fixed"], False, None, "shopfront", None, -1),
    "fl-h6": ("Double Hinged + Side Fixes + Fanlight", "Shopfront", ["fixed", "hinged", "hinged", "fixed"], True, None, "shopfront", None, -1),
    "fl-h7": ("Single Hinged Door + Side Fix", "Shopfront", ["fixed", "hinged"], False, None, "shopfront", None, -1),
    "fl-h8": ("L-Shape Hinged Door + Fixed", "Shower & Shopfront", ["hinged", "fixed"], False, "temp8", "bathroom", None, 0),
    "fl-s1": ("Single Sliding Door + Fix", "Sliding", ["fixed", "slider"], False, None, "shopfront", "scl", -1),
    "fl-s2": ("L-Shape Sliding Shower", "Shower", ["fixed", "slider", "fixed"], False, "temp8", "bathroom", "scl", 1),
    "fl-s3": ("Single Sliding Shower + Side Fixes", "Shower", ["fixed", "slider", "fixed"], False, "temp8", "bathroom", "scl", -1),
    "fl-s4": ("Double Sliding Shower + Side Fixes", "Shower", ["fixed", "slider", "slider", "fixed"], False, "temp8", "bathroom", "scl", -1),
    "fl-s5": ("Double Sliding + Side Fixes — Shopfront", "Shopfront", ["fixed", "slider", "slider", "fixed"], False, None, "shopfront", "scl", -1),
    "fl-s6": ("Single Sliding + Side Fixes — Shopfront", "Shopfront", ["fixed", "slider", "fixed"], False, None, "shopfront", "scl", -1),
    "fl-s7": ("Double Sliding + Side Fixes + Fanlight", "Shopfront", ["fixed", "slider", "slider", "fixed"], True, None, "shopfront", "scl", -1),
    "fl-s8": ("Single Sliding + Side Fixes + Fanlight", "Shopfront", ["fixed", "slider", "fixed"], True, None, "shopfront", "scl", -1),
    "fl-w1": ("Single Swing Door", "Swing door", ["door"], False, None, "shopfront", None, -1),
    "fl-w2": ("Double Swing Doors", "Swing door", ["door", "door"], False, None, "shopfront", None, -1),
    "fl-w3": ("Single Swing Door + Side Fix", "Swing door", ["fixed", "door"], False, None, "shopfront", None, -1),
    "fl-w4": ("Door in Middle + Side Fixes", "Swing door", ["fixed", "door", "fixed"], False, None, "shopfront", None, -1),
    "fl-w5": ("Double Doors in Middle + Side Fixes", "Swing door", ["fixed", "door", "door", "fixed"], False, None, "shopfront", None, -1),
    "fl-w6": ("Double Doors + Side Fixes + Fanlight", "Swing door", ["fixed", "door", "door", "fixed"], True, None, "shopfront", None, -1),
    "fl-w7": ("Single Door + Fanlight", "Swing door", ["door"], True, None, "shopfront", None, -1),
    "fl-w8": ("Single Door + Side Fix + Fanlight", "Swing door", ["fixed", "door"], True, None, "shopfront", None, -1),
    "fl-w9": ("L-Shape Swing Door + Fix", "Swing door", ["door", "fixed"], False, None, "shopfront", None, 0),
    "fl-part3": ("Partition — 3 Fixed", "Office partition", ["fixed", "fixed", "fixed"], False, None, "shopfront", None, -1),
    "fl-part4": ("Partition — 4 Fixed", "Office partition", ["fixed", "fixed", "fixed", "fixed"], False, None, "shopfront", None, -1),
    "fl-balust": ("Balustrade Run", "Terrace balustrade", ["fixed", "fixed", "fixed"], False, "temp12", "shopfront", None, -1),
}
FRAMELESS_GLASS = {  # FL_GLASS
    "temp8": "8mm clear tempered", "temp10": "10mm clear tempered",
    "temp12": "12mm clear tempered", "frost10": "10mm frosted tempered",
    "lam13": "13.52mm clear laminated",
}

PRODUCT_IDS = tuple(FRAME_PRODUCTS) + tuple(FRAMELESS_PRODUCTS)
GLASS_CODES = tuple(FRAME_GLASS) + tuple(FRAMELESS_GLASS)

# Sizes outside these are almost always a unit mistake (cm/inches/feet).
SIZE_LIMITS_MM = {"frame": (300, 6000, 300, 3500), "frameless": (400, 8000, 400, 3500)}


def family(product_id: str) -> str:
    return "frameless" if product_id in FRAMELESS_PRODUCTS else "frame"


def product_name(product_id: str) -> str:
    entry = FRAME_PRODUCTS.get(product_id) or FRAMELESS_PRODUCTS.get(product_id)
    return entry[0] if entry else product_id


def catalogue_text() -> str:
    """The catalogue as the spec agent sees it."""
    lines = ["FRAME (aluminium windows & doors) — product ids:"]
    for pid, (name, system, *_rest) in FRAME_PRODUCTS.items():
        lines.append(f"- {pid}: {name}")
    lines.append("Frame glass codes: " + "; ".join(f"{c} = {l}" for c, l in FRAME_GLASS.items()))
    lines.append("Frame colours: " + ", ".join(FRAME_COLOURS))
    lines.append("")
    lines.append("FRAMELESS (toughened glass) — product ids:")
    for pid, (name, use, panels, over, *_rest) in FRAMELESS_PRODUCTS.items():
        lines.append(f"- {pid}: {name} ({use}; panels left→right: {', '.join(panels)}"
                     f"{'; with fanlight above' if over else ''})")
    lines.append("Frameless glass codes: " + "; ".join(f"{c} = {l}" for c, l in FRAMELESS_GLASS.items()))
    return "\n".join(lines)


def _split(total: int, n: int) -> list[int]:
    base = total // n
    return [base] * (n - 1) + [total - base * (n - 1)]


def build_design(item: dict, ref: str, location: str = "") -> dict:
    """item: product_id, width_mm, height_mm, qty, glass, colour (validated)."""
    pid, w, h = item["product_id"], int(item["width_mm"]), int(item["height_mm"])
    qty = max(1, int(item.get("qty") or 1))
    if pid in FRAME_PRODUCTS:
        name, system, rate_key, cols, opening = FRAME_PRODUCTS[pid]
        glass = item.get("glass") if item.get("glass") in FRAME_GLASS else "5CF"
        colour = item.get("colour") if item.get("colour") in FRAME_COLOURS else "white"
        return {
            "category": "frame", "templateId": pid, "name": name, "ref": ref,
            "qty": qty, "location": location, "system": system, "finishType": "powder",
            "measurementStatus": "preliminary", "measurementSource": "WhatsApp (customer)",
            "width": w, "height": h, "cols": cols, "rows": 1, "frame": colour,
            "colourDescription": colour.title(),
            "colWidths": _split(w, cols), "rowHeights": [h],
            "cells": [{"glass": glass, "opening": opening, "panels": 1,
                       "rateKey": rate_key, "ratePerM2": FRAME_RATES[rate_key]}
                      for _ in range(cols)],
        }
    name, use, panels, over, glass_default, scene, slide, corner = FRAMELESS_PRODUCTS[pid]
    glass = item.get("glass") if item.get("glass") in FRAMELESS_GLASS else (glass_default or "temp10")
    return {
        "category": "frameless", "templateId": pid, "name": name, "ref": ref,
        "qty": qty, "location": location, "glassId": glass, "frame": "mill",
        "system": "standard", "finishType": "powder",
        "measurementStatus": "preliminary", "measurementSource": "WhatsApp (customer)",
        "width": w, "height": h, "cols": len(panels), "rows": 1,
        "colWidths": _split(w, len(panels)), "rowHeights": [h],
        "cells": [{"type": t, "glass": "clear", "opening": "fixed", "panels": 1} for t in panels],
        "overPanel": over, "doorH": 2100, "flSystem": "klpatches",
        "slideSystem": slide or "scl", "cornerAfter": corner, "scene": scene,
    }


def size_problem(item: dict) -> str:
    """A reason to double-check the size with the customer, or ''."""
    lo_w, hi_w, lo_h, hi_h = SIZE_LIMITS_MM[family(item["product_id"])]
    w, h = item.get("width_mm") or 0, item.get("height_mm") or 0
    if not (lo_w <= w <= hi_w and lo_h <= h <= hi_h):
        return (f"{product_name(item['product_id'])} {w}×{h} mm is outside the usual "
                f"range ({lo_w}–{hi_w} × {lo_h}–{hi_h} mm); likely a unit mix-up")
    return ""


def price_items(items: list[dict], location: str = "") -> dict:
    """Price exactly as the BMS will once the items are saved to a project:
    per-item totals like the share page, project total via the same
    _project_client_quote_totals (which adds the once-per-project labour)."""
    from .. import main as bms, schemas  # lazy: main imports this package
    lines, records = [], []
    for i, item in enumerate(items):
        design = build_design(item, ref=f"ITEM-{i + 1}", location=location)
        engine = schemas.DesignIn(**design).engine_dict()
        result = bms.calc_any_quote(engine)
        line_total = float(result.get("client_grand_total", result.get("grand_total", 0)) or 0)
        lines.append({**item, "name": product_name(item["product_id"]),
                      "family": family(item["product_id"]),
                      "line_total": round(line_total, 2)})
        records.append(SimpleNamespace(
            design_json=json.dumps(design), total=line_total,
            created_at=datetime(2000, 1, 1, 0, 0, i)))
    totals = bms._project_client_quote_totals(SimpleNamespace(items=records))
    return {"lines": lines, "totals": totals}
