"""
Number formatting and parsing utilities with Indian numbering localization (₹, Cr, Lakh).
"""

from typing import Any, List, Optional, Union


def parse_indian_number(text: Optional[Union[str, int, float]]) -> Optional[float]:
    """
    Parse a numeric string formatted in Indian notation into a float.
    Handles '₹', 'Cr', 'L', '%', commas, negative signs, brackets for negative '(123.4)'.
    Examples:
        '₹17,42,991Cr.' -> 1742991.0
        '1,288' -> 1288.0
        '23.3%' -> 23.3
        '(45.6)' -> -45.6
        '-' or '--' -> None
    """
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)

    cleaned = str(text).strip()
    if not cleaned or cleaned in ("-", "--", "None", "null", "N/A", "NA", ""):
        return None

    is_negative = False
    changed = True
    while changed and cleaned:
        changed = False
        if cleaned.startswith("(") and cleaned.endswith(")"):
            is_negative = True
            cleaned = cleaned[1:-1].strip()
            changed = True
        elif cleaned.startswith("-"):
            is_negative = True
            cleaned = cleaned[1:].strip()
            changed = True
        elif cleaned.startswith("+"):
            cleaned = cleaned[1:].strip()
            changed = True
        for token in ("₹", "Rs.", "Rs", "INR", "Cr.", "Cr", "Lakh", "L", "%", ","):
            if token in cleaned:
                cleaned = cleaned.replace(token, "").strip()
                changed = True

    if not cleaned:
        return None

    try:
        val = abs(float(cleaned))
        return -val if is_negative else val
    except ValueError:
        return None


def format_inr(
    amount: Optional[Union[int, float]],
    unit: str = "auto",
    decimals: int = 2,
) -> str:
    """
    Format a number in Indian Rupee notation (₹, Cr, Lakh).
    """
    if amount is None:
        return "N/A"

    sign = "-" if amount < 0 else ""
    abs_amt = abs(amount)

    if unit == "Cr" or (unit == "auto" and abs_amt >= 1e7):
        cr_val = abs_amt / 1e7
        return f"{sign}₹{cr_val:,.{decimals}f} Cr"
    elif unit == "Lakh" or (unit == "auto" and abs_amt >= 1e5):
        lakh_val = abs_amt / 1e5
        return f"{sign}₹{lakh_val:,.{decimals}f} L"
    else:
        return f"{sign}₹{abs_amt:,.{decimals}f}"


_SCREENER_TOOLTIP_SKIP_CLASSES = frozenset({
    "tooltip-text",
    "tooltiptext",
    "tooltip-content",
    "tooltip-body",
    "tooltip-inner",
    "ink-600",
    "ink-500",
    "ink-700",
    "sub-text",
    "help-text",
    "popover",
    "hidden",
    "hide",
    "d-none",
    "sr-only",
    "blue-icon",
})
_SCREENER_TOOLTIP_SPAN_HINT_CLASSES = frozenset({
    "sub", "small", "muted", "note", "info", "help", "hint", "desc",
})


def _has_nested_tooltip_descendant(tag: Any) -> bool:
    tag_classes = {c.lower() for c in (tag.get("class") or [])}
    is_wrapper = "has-tooltip" in tag_classes
    for desc in tag.find_all(True):
        if desc.get("role") == "tooltip":
            return True
        desc_classes = {c.lower() for c in (desc.get("class") or [])}
        if desc_classes & _SCREENER_TOOLTIP_SKIP_CLASSES:
            return True
        if is_wrapper and "tooltip" in desc_classes:
            return True
        if any(c.startswith("tooltip") and c != "tooltip" for c in desc_classes):
            return True
    return False


def extract_screener_row_label(cell: Any, *, trailing_plus_only: bool = False) -> str:
    """Extract a Screener table row label while excluding nested tooltip/prose elements."""
    from bs4 import NavigableString, Tag

    def _collect(node: Any) -> List[str]:
        parts: List[str] = []
        direct_text_present = any(
            isinstance(ch, NavigableString) and str(ch).strip()
            for ch in node.children
        )
        for child in node.children:
            if isinstance(child, NavigableString):
                s = str(child).strip()
                if s:
                    parts.append(s)
                continue
            if not isinstance(child, Tag):
                continue
            name = (child.name or "").lower()
            if name in ("script", "style", "svg"):
                continue
            if child.get("role") == "tooltip" or child.get("aria-hidden") == "true":
                continue
            classes = {c.lower() for c in (child.get("class") or [])}
            if classes & _SCREENER_TOOLTIP_SKIP_CLASSES:
                continue
            is_tooltip_cls = any(
                c == "tooltip" or c.startswith("tooltip-") or c.endswith("-tooltip")
                for c in classes
            )
            if is_tooltip_cls:
                if _has_nested_tooltip_descendant(child):
                    parts.extend(_collect(child))
                elif not direct_text_present and not parts:
                    # Keep a leaf .tooltip wrapper only when no sibling text exists.
                    other_siblings = [
                        sib for sib in node.children
                        if sib is not child and (
                            (isinstance(sib, NavigableString) and str(sib).strip())
                            or (isinstance(sib, Tag) and sib.get_text(strip=True))
                        )
                    ]
                    if not other_siblings:
                        parts.extend(_collect(child))
                continue
            if name in ("span", "div", "small", "p"):
                child_txt = child.get_text(" ", strip=True)
                has_sibling_text = direct_text_present or bool(parts)
                if has_sibling_text and (
                    name == "small"
                    or ":" in child_txt
                    or len(child_txt) > 20
                    or bool(classes & _SCREENER_TOOLTIP_SPAN_HINT_CLASSES)
                ):
                    continue
            parts.extend(_collect(child))
        return parts

    raw = " ".join(_collect(cell))
    if trailing_plus_only:
        return " ".join(raw.split()).rstrip("+").strip()
    return " ".join(raw.replace("+", " ").split()).strip()
