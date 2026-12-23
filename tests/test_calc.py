import unittest

from utils import calc


class CalculateTests(unittest.TestCase):
    def test_basic_arithmetic(self):
        cases = [
            ("2 + 3 * 4", 14),
            ("(2 + 3) * 4", 20),
            ("10 / 4", 2.5),
            ("10 // 4", 2),
            ("10 % 4", 2),
            ("2 ** 8", 256),
            ("2 ** -2", 0.25),
            ("-3 + +5", 2),
        ]
        for expression, expected in cases:
            with self.subTest(expression=expression):
                self.assertEqual(calc.calculate(expression), expected)

    def test_compact_float_formatting(self):
        cases = [
            ("0.18 * 240", "43.2"),
            ("0.1 + 0.2", "0.3"),
            ("4 / 2", "2"),
        ]
        for expression, expected in cases:
            with self.subTest(expression=expression):
                result = calc.calculate(expression)
                self.assertEqual(calc.format_result(result), expected)

    def test_rejects_non_arithmetic_constructs(self):
        expressions = [
            "__import__('os')",
            "open('secret')",
            "value + 1",
            "(1).__class__",
            "[1][0]",
            "lambda: 1",
            "True + 1",
            "1 if True else 2",
            "1, 2",
            "(-1) ** 0.5",
        ]
        for expression in expressions:
            with self.subTest(expression=expression):
                with self.assertRaises(calc.CalculationError):
                    calc.calculate(expression)

    def test_rejects_invalid_or_excessive_expressions(self):
        expressions = [
            "",
            " ",
            "1 +",
            "1 / 0",
            "1 % 0",
            "2 ** 101",
            "1e309",
            "1" * 201,
            "-" * 40 + "1",
            "(2 ** 100) ** 100",
        ]
        for expression in expressions:
            with self.subTest(expression=expression):
                with self.assertRaises(calc.CalculationError):
                    calc.calculate(expression)

    def test_rejects_non_string_input(self):
        for value in (None, 123):
            with self.subTest(value=value):
                with self.assertRaises(calc.CalculationError):
                    calc.calculate(value)


if __name__ == "__main__":
    unittest.main()
