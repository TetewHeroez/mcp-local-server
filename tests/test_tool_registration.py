import unittest

from tools import register_tools


class ToolRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, description: str = ""):
        def register(function):
            self.tools[function.__name__] = function
            return function

        return register


class ToolRegistrationTests(unittest.TestCase):
    def test_stage_one_tools_are_registered(self) -> None:
        registry = ToolRegistry()

        register_tools(registry)

        self.assertTrue({
            "git_status",
            "git_diff",
            "git_log",
            "git_restore",
            "system_resources",
            "inspect_pdf",
            "run_node_cmd",
        }.issubset(registry.tools))


if __name__ == "__main__":
    unittest.main()
