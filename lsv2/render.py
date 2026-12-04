import ast, math, operator, re
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from typing import cast
import numpy as np, numpy.typing as npt

# The range -> grey mapping is written once, in GREY, and that text is both what runs (evaluate) and what the report
# shows (latex): the two cannot differ. GREY is a small expression language (DESIGN.md "Grey formula"):
#   input <name>: <description>                one per input variable
#   output <name>: <description>               the variable the last line defines
#   <name> = <expression>   # <description>    definitions, in order; the output's definition comes last
# Expressions use Python syntax restricted to: numbers, names defined above, + - * / **, unary -, one comparison,
# `a if condition else b`, and the functions in FUNCTIONS. Everything is evaluated pointwise in float32, in the order
# written. Anything else is refused when the module loads. exact() evaluates the same text in rational arithmetic, to
# check the float32 evaluation where the domain is small enough to enumerate (encoder.check_levels).
GREY = """
input r: range of the pixel's first return, as stored in the range image [m]; negative: no return
output g: grey level of the pixel in the frame
meters = 75    # range mapped onto the grey scale [m]
levels = 256   # number of grey levels
g = 0 if r < 0 else clamp(floor(255 - levels * r / meters), 0, 255)
"""
R_MAX = 1000.0   # upper end of the range searched for the thresholds [m]

Array = npt.NDArray[np.float32]

@dataclass(frozen=True)
class Function:
    run: Callable[..., Array]   # a numpy function, applied elementwise
    tex: str                    # LaTeX of a call; {0}, {1}, ... are the LaTeX of the arguments
    exact: Callable[..., Fraction] | None = None   # the same in rational arithmetic; None: no exact form

def _floor(x: Fraction) -> Fraction: return Fraction(math.floor(x))
def _clamp(x: Fraction, lo: Fraction, hi: Fraction) -> Fraction: return min(max(x, lo), hi)
def _abs(x: Fraction) -> Fraction: return abs(x)
def _div(a: Fraction, b: Fraction) -> Fraction: return a / b

def _np(f: object) -> Callable[..., Array]: return cast(Callable[..., Array], f)

FUNCTIONS: dict[str, Function] = {
    "floor": Function(_np(np.floor), r"\left\lfloor {0} \right\rfloor", _floor),
    "clamp": Function(_np(np.clip), r"\operatorname{{clamp}}_{{[{1},\,{2}]}}\!\left({0}\right)", _clamp),
    "min": Function(_np(np.minimum), r"\min\left({0},\, {1}\right)", min),
    "max": Function(_np(np.maximum), r"\max\left({0},\, {1}\right)", max),
    "abs": Function(_np(np.abs), r"\left|{0}\right|", _abs),
    "sqrt": Function(_np(np.sqrt), r"\sqrt{{{0}}}"),
    "exp": Function(_np(np.exp), r"\exp\left({0}\right)"),
    "log": Function(_np(np.log), r"\ln\left({0}\right)"),
}
BINARY: dict[type[ast.operator], Callable[[Array, Array], Array]] = {
    ast.Add: np.add, ast.Sub: np.subtract, ast.Mult: np.multiply, ast.Div: np.divide, ast.Pow: np.power}
COMPARE: dict[type[ast.cmpop], tuple[Callable[[Array, Array], npt.NDArray[np.bool_]], str]] = {
    ast.Lt: (np.less, "<"), ast.LtE: (np.less_equal, r"\le"), ast.Gt: (np.greater, ">"), ast.GtE: (np.greater_equal, r"\ge")}

@dataclass(frozen=True)
class Formula:
    inputs: dict[str, str]                       # name -> description
    output: tuple[str, str]                      # (name, description)
    constants: dict[str, tuple[float, str]]      # name -> (value, description), in order
    expr: ast.expr                               # the output's definition
    defs: dict[str, ast.expr]                    # the constants' definitions, for exact()

def parse(text: str) -> Formula:
    inputs: dict[str, str] = {}; output: tuple[str, str] | None = None
    defs: list[tuple[str, ast.expr, str]] = []
    for n, raw in enumerate(text.strip().splitlines(), 1):
        line, _, doc = raw.partition("#"); line, doc = line.strip(), doc.strip()
        if m := re.fullmatch(r"(input|output)\s+(\w+)\s*:\s*(.+)", raw.strip()):
            if m[1] == "input": inputs[m[2]] = m[3]
            else: output = (m[2], m[3])
        elif m := re.fullmatch(r"(\w+)\s*=\s*(.+)", line): defs.append((m[1], ast.parse(m[2], mode="eval").body, doc))
        elif line: raise ValueError(f"GREY line {n}: not an input, output or definition: {raw!r}")
    if output is None or not defs or defs[-1][0] != output[0]: raise ValueError("GREY: the last definition must be the output's")
    constants: dict[str, tuple[float, str]] = {}
    for name, expr, doc in defs[:-1]:
        _check(expr, set(constants), name)
        constants[name] = (float(_eval(expr, {k: _f32(v) for k, (v, _) in constants.items()})), doc)
    _check(defs[-1][1], set(constants) | set(inputs), output[0])
    return Formula(inputs, output, constants, defs[-1][1], {name: expr for name, expr, _ in defs[:-1]})

def _check(node: ast.expr, names: set[str], where: str) -> None:
    for n in ast.walk(node):
        ok = isinstance(n, (ast.Constant, ast.BinOp, ast.UnaryOp, ast.Compare, ast.IfExp, ast.Call, ast.Name, ast.Load,
                            ast.USub, *BINARY, *COMPARE)) \
             and not (isinstance(n, ast.Constant) and not isinstance(n.value, (int, float))) \
             and not (isinstance(n, ast.Compare) and len(n.ops) != 1) \
             and not (isinstance(n, ast.Call) and not (isinstance(n.func, ast.Name) and n.func.id in FUNCTIONS and not n.keywords)) \
             and not (isinstance(n, ast.Name) and n.id not in names and n.id not in FUNCTIONS)
        if not ok: raise ValueError(f"GREY, definition of {where}: {ast.unparse(n) if isinstance(n, ast.expr) else type(n).__name__} is outside the language")

def _eval(node: ast.expr, env: dict[str, Array]) -> Array:
    match node:
        case ast.Constant(value=v): return _f32(cast(float, v))
        case ast.Name(id=name): return env[name]
        case ast.UnaryOp(operand=x): return np.negative(_eval(x, env))
        case ast.BinOp(left=a, op=op, right=b): return BINARY[type(op)](_eval(a, env), _eval(b, env))
        case ast.Compare(left=a, ops=[op], comparators=[b]): return cast(Array, COMPARE[type(op)][0](_eval(a, env), _eval(b, env)))
        case ast.IfExp(test=t, body=x, orelse=y): return np.where(_eval(t, env), _eval(x, env), _eval(y, env)).astype(np.float32)
        case ast.Call(func=ast.Name(id=f), args=args): return FUNCTIONS[f].run(*(_eval(a, env) for a in args))
        case _: raise ValueError(f"GREY: cannot evaluate {ast.unparse(node)}")

def _f32(v: float) -> Array: return np.array(v, dtype=np.float32)

def evaluate(f: Formula, **inputs: Array) -> Array:
    return _eval(f.expr, {**{k: _f32(v) for k, (v, _) in f.constants.items()}, **{k: v.astype(np.float32) for k, v in inputs.items()}})

EXACT_BINARY: dict[type[ast.operator], Callable[[Fraction, Fraction], Fraction]] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: _div}
EXACT_COMPARE: dict[type[ast.cmpop], Callable[[Fraction, Fraction], bool]] = {
    ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}

def _exact(node: ast.expr, env: dict[str, Fraction]) -> Fraction:
    # booleans travel as Fraction(0 or 1); a power needs an integer exponent; sqrt, exp, log have no exact form
    match node:
        case ast.Constant(value=v): return Fraction(cast(float, v))
        case ast.Name(id=name): return env[name]
        case ast.UnaryOp(operand=x): return -_exact(x, env)
        case ast.BinOp(left=a, op=ast.Pow(), right=b):
            e = _exact(b, env)
            if e.denominator != 1: raise ValueError(f"GREY: {ast.unparse(node)} has no exact value")
            return _exact(a, env) ** int(e)
        case ast.BinOp(left=a, op=op, right=b): return EXACT_BINARY[type(op)](_exact(a, env), _exact(b, env))
        case ast.Compare(left=a, ops=[op], comparators=[b]): return Fraction(int(EXACT_COMPARE[type(op)](_exact(a, env), _exact(b, env))))
        case ast.IfExp(test=t, body=x, orelse=y): return _exact(x, env) if _exact(t, env) else _exact(y, env)
        case ast.Call(func=ast.Name(id=name), args=args):
            fn = FUNCTIONS[name].exact
            if fn is None: raise ValueError(f"GREY: {name} has no exact value")
            return fn(*(_exact(a, env) for a in args))
        case _: raise ValueError(f"GREY: cannot evaluate {ast.unparse(node)}")

def exact(f: Formula, **inputs: Fraction) -> Fraction:
    env: dict[str, Fraction] = {}
    for name, expr in f.defs.items(): env[name] = _exact(expr, env)
    return _exact(f.expr, {**env, **inputs})

# LaTeX: constants appear as their values; precedence decides the parentheses
def number(v: float) -> str:
    if v == int(v): return str(int(v))
    text = f"{v:.6g}"
    if "e" in text: m, e = text.split("e"); return rf"{m} \times 10^{{{int(e)}}}"
    return text

def symbol(name: str) -> str: return name if len(name) == 1 else rf"\mathit{{{name}}}"

def _numeric(node: ast.expr, f: Formula) -> bool:   # a coefficient: written before what it multiplies, without a dot
    match node:
        case ast.Constant(): return True
        case ast.Name(id=name): return name in f.constants
        case ast.BinOp(left=a, op=ast.Div() | ast.Mult(), right=b): return _numeric(a, f) and _numeric(b, f)
        case _: return False

def _prec(node: ast.expr) -> int:
    match node:
        case ast.IfExp(): return 0
        case ast.Compare(): return 1
        case ast.BinOp(op=ast.Add() | ast.Sub()): return 2
        case ast.BinOp(op=ast.Mult()): return 3
        case ast.UnaryOp(): return 4
        case ast.BinOp(op=ast.Pow()): return 5
        case _: return 6   # atoms, calls and fractions (which carry their own grouping)

def _tex(node: ast.expr, f: Formula) -> str:
    def sub(x: ast.expr, p: int) -> str:
        t = _tex(x, f)
        return rf"\left({t}\right)" if _prec(x) < p else t
    match node:
        case ast.Constant(value=v): return number(cast(float, v))
        case ast.Name(id=name) if name in f.constants: return number(f.constants[name][0])
        case ast.Name(id=name): return symbol(name)
        case ast.UnaryOp(operand=x): return "-" + sub(x, 5)
        case ast.BinOp(left=a, op=ast.Add(), right=b): return f"{sub(a, 2)} + {sub(b, 3)}"
        case ast.BinOp(left=a, op=ast.Sub(), right=b): return f"{sub(a, 2)} - {sub(b, 3)}"
        case ast.BinOp(left=a, op=ast.Mult(), right=b):
            joint = r"\," if _numeric(a, f) else r" \cdot "
            return f"{sub(a, 3)}{joint}{sub(b, 4)}"
        case ast.BinOp(left=a, op=ast.Div(), right=b): return rf"\dfrac{{{_tex(a, f)}}}{{{_tex(b, f)}}}"
        case ast.BinOp(left=a, op=ast.Pow(), right=b): return f"{sub(a, 6)}^{{{_tex(b, f)}}}"
        case ast.Compare(left=a, ops=[op], comparators=[b]): return f"{sub(a, 2)} {COMPARE[type(op)][1]} {sub(b, 2)}"
        case ast.IfExp():
            rows: list[str] = []; n: ast.expr = node
            while isinstance(n, ast.IfExp): rows.append(rf"{_tex(n.body, f)} & \text{{if }} {_tex(n.test, f)}"); n = n.orelse
            rows.append(rf"{_tex(n, f)} & \text{{otherwise}}")
            return r"\begin{cases} " + r" \\ ".join(rows) + r" \end{cases}"
        case ast.Call(func=ast.Name(id=name), args=args): return FUNCTIONS[name].tex.format(*(_tex(a, f) for a in args))
        case _: raise ValueError(f"GREY: cannot typeset {ast.unparse(node)}")

def latex(f: Formula) -> str: return f"{_tex(ast.Name(id=f.output[0]), f)} = {_tex(f.expr, f)}"

# Thresholds of what the code computes, found by bisection over the float32 values of r >= 0 (the mapping must be
# monotone there; checked on a grid). Each entry: (g, first r with that g, last r with that g).
def _bits(x: float) -> int: return np.array([x], np.float32).view(np.uint32).item()
def _value(b: int) -> float: return np.array([b], np.uint32).view(np.float32).item()

def levels(f: Formula) -> list[tuple[int, float, float]] | None:
    (name,) = f.inputs
    def g(b: int) -> int: return int(evaluate(f, **{name: np.array([b], np.uint32).view(np.float32)}).item())
    out: list[tuple[int, float, float]] = []; lo, top = _bits(0.0), _bits(R_MAX)
    while True:
        v = g(lo); a, b = lo, top
        if g(top) == v: out.append((v, _value(lo), _value(top))); break
        while a < b:   # last bit pattern still giving v
            m = (a + b + 1) // 2
            if g(m) == v: a = m
            else: b = m - 1
        out.append((v, _value(lo), _value(a))); lo = a + 1
    grid = np.linspace(0, R_MAX, 200_001, dtype=np.float32)
    got, want = evaluate(f, **{name: grid}), np.empty_like(grid)
    for v, a, b in out: want[(grid >= a) & (grid <= b)] = v
    return out if np.array_equal(got, want) else None

FORMULA = parse(GREY)

def render(range_m: npt.NDArray[np.float32]) -> npt.NDArray[np.uint8]: return evaluate(FORMULA, **{next(iter(FORMULA.inputs)): range_m}).astype(np.uint8)
