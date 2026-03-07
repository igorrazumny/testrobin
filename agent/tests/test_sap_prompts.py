"""Tests for SAP GUI-specific grounding prompts (TR-507)."""

from agent.sap_prompts import classify_sap_element, get_sap_prompt, SAP_ELEMENTS


def test_classify_transaction_code():
    assert classify_sap_element("transaction code field") == "transaction_code"
    assert classify_sap_element("Enter tcode MM01") == "transaction_code"
    assert classify_sap_element("T-code input") == "transaction_code"


def test_classify_ok_code():
    assert classify_sap_element("OK code button") == "ok_code"
    assert classify_sap_element("click the green checkmark") == "ok_code"


def test_classify_table_cell():
    assert classify_sap_element("table cell row 3 Material") == "table_cell"
    assert classify_sap_element("ALV grid first row") == "table_cell"


def test_classify_toolbar():
    assert classify_sap_element("Save toolbar button") == "toolbar_button"
    assert classify_sap_element("click the save icon") == "toolbar_button"


def test_classify_input_field():
    assert classify_sap_element("Material number input") == "input_field"
    assert classify_sap_element("Plant field") == "input_field"


def test_classify_dropdown():
    assert classify_sap_element("Storage location dropdown") == "dropdown"
    assert classify_sap_element("select from drop-down") == "dropdown"


def test_classify_tab():
    assert classify_sap_element("Basic Data tab") == "tab"


def test_classify_tree():
    assert classify_sap_element("expand tree node") == "tree_node"
    assert classify_sap_element("collapse Purchase Orders") == "tree_node"


def test_classify_status_bar():
    assert classify_sap_element("status bar message") == "status_bar"


def test_classify_menu():
    assert classify_sap_element("System menu item") == "menu_item"


def test_classify_generic():
    assert classify_sap_element("the big blue button") == "generic"
    assert classify_sap_element("submit form") == "generic"


def test_sap_prompt_includes_target():
    prompt = get_sap_prompt("transaction code field")
    assert "transaction code field" in prompt
    assert "SAP GUI" in prompt


def test_sap_prompt_with_hint():
    prompt = get_sap_prompt("click the dropdown arrow")
    assert "dropdown" in prompt.lower() or "SAP GUI" in prompt


def test_sap_prompt_generic_fallback():
    prompt = get_sap_prompt("some random element")
    assert "SAP GUI" in prompt
    assert "widget library" in prompt


def test_all_element_types_have_hints():
    for key, info in SAP_ELEMENTS.items():
        assert "hint" in info, f"Missing hint for {key}"
        assert "example" in info, f"Missing example for {key}"
        assert len(info["hint"]) > 20, f"Hint too short for {key}"
