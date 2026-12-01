import unittest

from sdk.jsonexpr.expr_evaluator import ExprEvaluator
from sdk.jsonexpr.json_expr import JsonExpr
from sdk.jsonexpr.operators.in_operator import InOperator

VARS = {
    "a": 1,
    "b": True,
    "c": False,
    "d": [1, 2, 3],
    "e": [1, {"z": 2}, 3],
    "f": {"y": {"x": 3, "0": 10}},
    "s": "abcdef",
    "n": None,
}

# (haystack, needle, expected): every `in` case, which `contains` must
# reproduce exactly. A list matches by evaluator.compare, a string haystack
# by substring, a map haystack by key; anything else is null.
CASES = [
    # The cases test_in.py checks.
    ("y", "f", False),
    (0, 1, None),
    # Lists.
    ([1, 2, 3], 2, True),
    ([1, 2, 3], 4, False),
    ([1, 2, 3], "2", True),
    (["1", "2"], 2, True),
    ([True, False], True, True),
    ([True], 1, True),
    ([], 1, False),
    ([1, 2], None, False),
    ([None], None, True),
    ([[1]], [1], True),
    ([{"z": 2}], {"z": 2}, True),
    (["abc"], "b", False),
    # String haystacks.
    ("abcdef", "cde", True),
    ("abcdef", "xyz", False),
    ("abcdef", "", True),
    ("abc123", 123, True),
    ("abc1.5", 1.5, True),
    ("xTruex", True, True),
    ("abcdef", None, False),
    ("", "", True),
    ("", "a", False),
    # Map haystacks.
    ({"x": 1, "0": 2}, "x", True),
    ({"x": 1, "0": 2}, "y", False),
    ({"x": 1, "0": 2}, 0, True),
    ({"x": 1}, 1, False),
    ({"x": 1}, None, False),
    ({}, "x", False),
    # Neither a list, a string nor a map.
    (None, 1, None),
    (None, None, None),
    (1, 1, None),
    (1.5, 1, None),
    (True, True, None),
]


class ContainsTest(unittest.TestCase):
    evaluator = ExprEvaluator(JsonExpr().operators, VARS)

    def test_contains_is_registered_as_the_in_operator(self):
        operators = JsonExpr().operators
        self.assertIsInstance(operators["contains"], InOperator)
        self.assertIsInstance(operators["in"], InOperator)

    def test_every_in_case_gives_the_same_result_through_contains(self):
        operators = JsonExpr().operators
        for haystack, needle, expected in CASES:
            case = (haystack, needle)
            through_in = operators["in"].binary(
                self.evaluator, haystack, needle)
            through_contains = operators["contains"].binary(
                self.evaluator, haystack, needle)
            self.assertEqual(expected, through_in, case)
            self.assertIs(type(expected), type(through_in), case)
            self.assertEqual(through_in, through_contains, case)
            self.assertIs(type(through_in), type(through_contains), case)

    def test_contains_evaluates_like_in_inside_expressions(self):
        # Through the evaluator: operand expressions, variables, nulls and
        # the audience boolean conversion.
        json_expr = JsonExpr()
        operands = [
            [{"var": "d"}, {"value": 2}],
            [{"var": "d"}, {"value": 9}],
            [{"var": "s"}, {"value": "cd"}],
            [{"var": "f"}, {"value": "y"}],
            [{"var": "n"}, {"value": 1}],
            [{"var": "missing"}, {"value": 1}],
            [{"var": "d"}, {"var": "missing"}],
            [{"value": [1, 2]}, {"var": "a"}],
            [{"var": "e"}, {"value": 3}],
            [{"value": "abc"}],
            [],
            {"value": "abc"},
            None,
        ]
        for args in operands:
            for var in (VARS, {}):
                via_in = json_expr.evaluate_expr({"in": args}, var)
                via_contains = json_expr.evaluate_expr(
                    {"contains": args}, var)
                self.assertEqual(via_in, via_contains, (args, var))
                self.assertIs(type(via_in), type(via_contains), (args, var))
                self.assertEqual(
                    json_expr.evaluate_boolean_expr({"in": args}, var),
                    json_expr.evaluate_boolean_expr({"contains": args}, var),
                    (args, var))


if __name__ == "__main__":
    unittest.main()
