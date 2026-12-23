"""Veilige rekenmachine voor de calculate-tool (stap 19).

Alleen numerieke constanten, haakjes, unaire plus/min en de operatoren
+, -, *, /, //, % en ** zijn toegestaan. Namen, functie-calls, attributen
en andere Python-constructies worden geweigerd.
"""

import ast
import math
import operator

MAX_EXPRESSION_LENGTH = 200
MAX_DEPTH = 32
MAX_EXPONENT = 100
MAX_INT_BITS = 4096

_BINARY_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_UNARY_OPERATORS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


class CalculationError(ValueError):
    """De expressie is ongeldig, onveilig of buiten de toegestane grenzen."""


def _check_number(value) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalculationError("Alleen reële getallen zijn toegestaan.")
    if isinstance(value, int) and value.bit_length() > MAX_INT_BITS:
        raise CalculationError("Het resultaat is te groot.")
    if isinstance(value, float) and not math.isfinite(value):
        raise CalculationError("Het resultaat is niet eindig.")
    return value


def _power(base: int | float, exponent: int | float) -> int | float:
    if abs(exponent) > MAX_EXPONENT:
        raise CalculationError(f"De exponent mag maximaal {MAX_EXPONENT} zijn.")
    if (
        isinstance(base, int)
        and isinstance(exponent, int)
        and exponent > 0
        and abs(base) > 1
        and abs(base).bit_length() * exponent > MAX_INT_BITS
    ):
        raise CalculationError("Het resultaat is te groot.")
    return operator.pow(base, exponent)


def _eval_node(node: ast.AST, depth: int = 0) -> int | float:
    if depth > MAX_DEPTH:
        raise CalculationError("De expressie is te diep genest.")

    if isinstance(node, ast.Constant):
        return _check_number(node.value)

    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPERATORS:
        value = _eval_node(node.operand, depth + 1)
        return _check_number(_UNARY_OPERATORS[type(node.op)](value))

    if isinstance(node, ast.BinOp):
        left = _eval_node(node.left, depth + 1)
        right = _eval_node(node.right, depth + 1)
        if isinstance(node.op, ast.Pow):
            result = _power(left, right)
        elif type(node.op) in _BINARY_OPERATORS:
            result = _BINARY_OPERATORS[type(node.op)](left, right)
        else:
            raise CalculationError("Deze operator wordt niet ondersteund.")
        return _check_number(result)

    raise CalculationError("Deze expressie wordt niet ondersteund.")


def format_result(value: int | float) -> str:
    """Compacte weergave voor Telegram, met maximaal 15 significante cijfers."""
    if isinstance(value, float):
        if value == 0:
            return "0"
        return format(value, ".15g")
    return str(value)


def calculate(expression: str) -> int | float:
    """Evalueer een rekenkundige expressie zonder Python-code uit te voeren."""
    if not isinstance(expression, str):
        raise CalculationError("De expressie moet tekst zijn.")
    expression = expression.strip()
    if not expression:
        raise CalculationError("De expressie is leeg.")
    if len(expression) > MAX_EXPRESSION_LENGTH:
        raise CalculationError("De expressie is te lang.")

    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, ValueError, RecursionError):
        raise CalculationError("Ongeldige rekenkundige expressie.") from None

    try:
        return _check_number(_eval_node(tree.body))
    except CalculationError:
        raise
    except (ArithmeticError, ValueError):
        raise CalculationError("Ongeldige berekening, bijvoorbeeld deling door nul.") from None
