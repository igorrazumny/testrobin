"""TestRobin Agent — SAP GUI-specific grounding prompts (TR-507).

Optimized prompt templates for SAP GUI for Windows elements.
SAP has a distinctive widget library that requires specific guidance
for vision-based element grounding.
"""

# SAP GUI element types for structured prompts
SAP_ELEMENTS = {
    "transaction_code": {
        "hint": "Look for the command/transaction field at the very top of the SAP window, "
                "typically showing a text box with '/n' prefix or 'OK-Code' label. "
                "It is usually directly below the SAP toolbar icons.",
        "example": "Transaction code field (top-left, below toolbar)",
    },
    "ok_code": {
        "hint": "The OK Code (green checkmark / Enter button) is the small button to the "
                "left of the transaction code field. It looks like a green checkmark icon.",
        "example": "OK Code button (green checkmark next to transaction field)",
    },
    "table_cell": {
        "hint": "SAP tables (ALV grids) have a specific look: alternating row colors, "
                "column headers with sort indicators, and a visible grid. "
                "Table cells have thin borders and right-aligned numbers.",
        "example": "Cell at row 3, column 'Material' in the ALV grid",
    },
    "toolbar_button": {
        "hint": "SAP toolbar buttons are small square icons in the top toolbar area. "
                "They may have tooltips. Common ones: Save (floppy disk), Back (yellow arrow), "
                "Cancel (red X), Execute (clock with checkmark), Print (printer).",
        "example": "Save button (floppy disk icon in toolbar)",
    },
    "input_field": {
        "hint": "SAP input fields are white rectangular boxes, often preceded by a label "
                "on the left. They may have a dropdown arrow on the right side. "
                "Required fields often have a checkmark icon or asterisk.",
        "example": "Material Number input field",
    },
    "dropdown": {
        "hint": "SAP dropdowns look like input fields but with a small downward arrow "
                "button on the right side. Clicking the arrow opens a selection list.",
        "example": "Plant dropdown field",
    },
    "tab": {
        "hint": "SAP tab strips show tabs as labeled rectangles at the top of a section. "
                "The active tab appears raised/highlighted. Inactive tabs are slightly "
                "recessed or grayed out.",
        "example": "Basic Data tab in material master",
    },
    "tree_node": {
        "hint": "SAP tree controls show expandable/collapsible nodes with +/- icons "
                "or triangles. Folders are represented with yellow folder icons. "
                "Selected nodes are highlighted in blue.",
        "example": "Expand 'Purchase Order' node in the tree",
    },
    "status_bar": {
        "hint": "The SAP status bar is at the very bottom of the window. It shows "
                "messages (green = success, yellow = warning, red = error) and "
                "system information on the right side.",
        "example": "Status bar message area (bottom of window)",
    },
    "menu_item": {
        "hint": "SAP menus are standard Windows-style dropdown menus accessed from "
                "the menu bar (System, Edit, Favorites, etc.). Menu items may have "
                "keyboard shortcuts shown on the right.",
        "example": "System > User Profile > Own Data menu item",
    },
}

# Prompt template enhanced for SAP GUI
SAP_LOCATE_PROMPT = """You are a UI automation assistant specialized in SAP GUI for Windows.
Look at this screenshot of an SAP GUI window and find the element described below.

Target element: {target_description}

SAP GUI context:
{sap_context}

Return ONLY a JSON object with these fields:
- "found": true/false
- "x": center x coordinate of the element (integer pixels from top-left)
- "y": center y coordinate of the element (integer pixels from top-left)
- "confidence": 0.0 to 1.0
- "element_type": SAP element type (transaction_code, ok_code, table_cell, toolbar_button, input_field, dropdown, tab, tree_node, status_bar, menu_item, or other)
- "description": brief description of what you found

If you cannot find the element, set found=false and explain in description.
Return ONLY valid JSON, no markdown or extra text."""


def get_sap_prompt(target_description: str) -> str:
    """Generate an SAP-optimized grounding prompt.

    Analyzes the target description to determine which SAP element type
    is being searched for and includes relevant hints.
    """
    target_lower = target_description.lower()
    context_parts = []

    # Match target to SAP element types
    for element_type, info in SAP_ELEMENTS.items():
        keywords = element_type.replace("_", " ").split()
        if any(kw in target_lower for kw in keywords):
            context_parts.append(f"- {info['hint']}")
            break

    # Add general SAP context if no specific match
    if not context_parts:
        context_parts.append(
            "- SAP GUI uses a distinctive Windows-native widget library. "
            "Elements have specific visual styles: gray backgrounds, sunken borders "
            "for input fields, raised borders for buttons, and a characteristic "
            "toolbar with small icon buttons."
        )

    sap_context = "\n".join(context_parts)
    return SAP_LOCATE_PROMPT.format(
        target_description=target_description,
        sap_context=sap_context,
    )


def classify_sap_element(target_description: str) -> str:
    """Classify a target description into an SAP element type.

    Returns the SAP element type key or 'generic' if no match.
    """
    target_lower = target_description.lower()

    # Priority ordering for classification
    priority_checks = [
        ("transaction", "transaction_code"),
        ("tcode", "transaction_code"),
        ("t-code", "transaction_code"),
        ("ok code", "ok_code"),
        ("ok-code", "ok_code"),
        ("okcode", "ok_code"),
        ("enter button", "ok_code"),
        ("checkmark", "ok_code"),
        ("table", "table_cell"),
        ("cell", "table_cell"),
        ("grid", "table_cell"),
        ("alv", "table_cell"),
        ("toolbar", "toolbar_button"),
        ("icon", "toolbar_button"),
        ("save button", "toolbar_button"),
        ("back button", "toolbar_button"),
        ("input", "input_field"),
        ("field", "input_field"),
        ("text box", "input_field"),
        ("dropdown", "dropdown"),
        ("drop-down", "dropdown"),
        ("combo", "dropdown"),
        ("tab", "tab"),
        ("tree", "tree_node"),
        ("node", "tree_node"),
        ("expand", "tree_node"),
        ("collapse", "tree_node"),
        ("status", "status_bar"),
        ("message", "status_bar"),
        ("menu", "menu_item"),
    ]

    for keyword, element_type in priority_checks:
        if keyword in target_lower:
            return element_type

    return "generic"
