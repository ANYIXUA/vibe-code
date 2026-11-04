"""Structured literal tool arguments carry an explicit pass-through contract."""
from app.services.codeagent_mcp_tools import (
    _LITERAL_ARGUMENT_CONTRACTS,
    get_mcp_tool_definition,
    mcp_tool_definitions_as_dicts,
)


def test_every_declared_contract_targets_a_real_tool_argument():
    for tool_name, argument in _LITERAL_ARGUMENT_CONTRACTS:
        definition = get_mcp_tool_definition(tool_name)
        assert definition is not None, tool_name
        assert argument in definition.input_schema["properties"], f"{tool_name}.{argument}"


def test_declared_contracts_reach_the_model_facing_schema():
    serialized = {item["name"]: item for item in mcp_tool_definitions_as_dicts()}
    for (tool_name, argument), expected in _LITERAL_ARGUMENT_CONTRACTS.items():
        property_schema = serialized[tool_name]["input_schema"]["properties"][argument]
        assert property_schema["description"] == expected


def test_contracts_do_not_weaken_argument_validation():
    for tool_name, _argument in _LITERAL_ARGUMENT_CONTRACTS:
        schema = get_mcp_tool_definition(tool_name).input_schema
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert isinstance(schema["properties"], dict)


def test_contracts_stay_scoped_to_declared_arguments():
    # A declared tool keeps its length bounds; an argument with no contract keeps no description.
    pattern = get_mcp_tool_definition("grep_search_pattern").input_schema["properties"]["pattern"]
    assert pattern["maxLength"] == 1000
    assert pattern["description"] == _LITERAL_ARGUMENT_CONTRACTS[("grep_search_pattern", "pattern")]
    query = get_mcp_tool_definition("search_code").input_schema["properties"]["query"]
    assert "description" not in query
