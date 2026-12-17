"""Restricted AST + Decimal deterministic sandbox calculator with:
1. Verbatim Numeric Grounding against referenced evidence chunks
2. Declarative `variable_units` table-driven unit conversion (zero manual zero-counting!)
3. Guard against manual power-of-10 unit conversion mistakes
"""
from __future__ import annotations

import ast
import re
from decimal import Decimal, DivisionByZero, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Set

from .schema import UNITS
from .verification import (
    CalcStore,
    EvidenceStore,
    _SCALING_CONSTANTS,
    extract_numeric_decimals,
)


_ALLOWED_BINOPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.Mod: lambda a, b: a % b,
}
_ALLOWED_UNARYOPS = {
    ast.UAdd: lambda a: +a,
    ast.USub: lambda a: -a,
}
_ALLOWED_FUNCS = {
    "abs": abs,
    "min": min,
    "max": max,
}
_MAX_AST_NODES = 120
_MONETARY_UNITS = {"元", "千元", "万元", "百万元", "亿元"}
_MANUAL_SCALE_RE = re.compile(r"(?<![\d.])(?:1000|10000|100000|1000000|10000000|100000000)(?![\d.])")


def normalize_unit_name(raw_unit: str) -> str:
    u = (raw_unit or "").strip()
    for prefix in ("人民币", "CNY", "RMB", "美元", "USD", "港元", "港币", "HKD"):
        if u.upper().startswith(prefix.upper()) and len(u) > len(prefix):
            u = u[len(prefix) :].strip()
    return u


class SafeCalcError(ValueError):
    pass


def _eval_decimal_ast(node: ast.AST, env: Dict[str, Decimal]) -> Decimal:
    if isinstance(node, ast.Expression):
        return _eval_decimal_ast(node.body, env)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise SafeCalcError(f"Unsupported constant literal: {node.value!r}")
        return Decimal(str(node.value))
    if hasattr(ast, "Num") and isinstance(node, ast.Num):
        return Decimal(str(node.n))
    if isinstance(node, ast.Name):
        if node.id not in env:
            raise SafeCalcError(f"Unknown variable '{node.id}'; pass it in `variables`")
        return env[node.id]
    if isinstance(node, ast.UnaryOp):
        op_type = type(node.op)
        if op_type not in _ALLOWED_UNARYOPS:
            raise SafeCalcError(f"Unsupported unary operator: {op_type.__name__}")
        return _ALLOWED_UNARYOPS[op_type](_eval_decimal_ast(node.operand, env))
    if isinstance(node, ast.BinOp):
        op_type = type(node.op)
        left = _eval_decimal_ast(node.left, env)
        right = _eval_decimal_ast(node.right, env)
        if isinstance(node.op, ast.Pow):
            if abs(right) > Decimal(20):
                raise SafeCalcError("Exponent magnitude exceeds safety cap (20)")
            return left ** right
        if op_type not in _ALLOWED_BINOPS:
            raise SafeCalcError(f"Unsupported binary operator: {op_type.__name__}")
        return _ALLOWED_BINOPS[op_type](left, right)
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.keywords:
            raise SafeCalcError("Only simple calls to abs/round/min/max are allowed")
        fn_name = node.func.id
        args = [_eval_decimal_ast(a, env) for a in node.args]
        if fn_name == "round":
            if len(args) == 1:
                return args[0].quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            if len(args) == 2:
                digits = int(args[1])
                if not (0 <= digits <= 10):
                    raise SafeCalcError("round() digits must be between 0 and 10")
                quant = Decimal("1") if digits == 0 else Decimal("1." + "0" * digits)
                return args[0].quantize(quant, rounding=ROUND_HALF_UP)
            raise SafeCalcError("round() takes 1 or 2 positional arguments")
        if fn_name in _ALLOWED_FUNCS:
            if not args:
                raise SafeCalcError(f"{fn_name}() requires arguments")
            return _ALLOWED_FUNCS[fn_name](*args) if len(args) > 1 else _ALLOWED_FUNCS[fn_name](args[0])
        raise SafeCalcError(f"Disallowed function call: {fn_name}()")
    raise SafeCalcError(f"Disallowed syntax node: {type(node).__name__}")


def _format_decimal(val: Decimal, unit: str) -> tuple[str, str]:
    if val == val.to_integral_value():
        plain = str(int(val))
        comma_str = f"{int(val):,}"
    else:
        q = val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        plain = format(q, "f").rstrip("0").rstrip(".")
        parts = plain.split(".")
        int_part = f"{int(parts[0]):,}" if parts[0] not in ("-0", "") else parts[0]
        if plain.startswith("-0.") and not int_part.startswith("-"):
            int_part = "-0"
        comma_str = f"{int_part}.{parts[1]}" if len(parts) > 1 else int_part

    formatted = f"{comma_str} {unit}".strip()
    if unit in ("元", "千元", "万元") and unit in UNITS:
        yuan = val * UNITS[unit]
        if abs(yuan) >= Decimal("100000000"):
            yi = (yuan / Decimal("100000000")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            formatted += f" (折合 {yi:,} 亿元)"
    return plain, formatted


def run_python_calculator(
    expression: str,
    variables: Dict[str, Any],
    unit: str,
    description: str,
    source_evidence_ids: List[str],
    evidence_store: EvidenceStore,
    calc_store: CalcStore,
    variable_units: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Execute AST-sandboxed Decimal calculation after grounding inputs and auto-aligning units."""
    expr = (expression or "").strip()
    target_unit = normalize_unit_name(unit)
    if not expr or len(expr) > 400:
        return {"status": "error", "error": "expression is empty or exceeds 400 chars"}
    if not isinstance(variables, dict) or not variables:
        return {"status": "error", "error": "variables must be a non-empty mapping of variable_name -> numeric_string"}
    if not source_evidence_ids:
        return {"status": "error", "error": "source_evidence_ids is required (e.g. ['E1', 'E2'])"}

    # 1. Validate referenced evidence IDs (and prior [C#] calc results)
    missing_ids: List[str] = []
    allowed_numbers: Set[Decimal] = set()
    seen_units: Set[str] = set()
    seen_scopes: Set[str] = set()
    seen_currencies: Set[str] = set()

    for ref_id in source_evidence_ids:
        ref_id = str(ref_id).strip().strip("[]")
        ev = evidence_store.get(ref_id)
        if ev is not None:
            if ev.source_tier == "unverified_snippet":
                return {
                    "status": "error",
                    "error": f"证据 [{ref_id}] 为未经原文核验的网页摘要 (unverified_snippet)，不可作为计算输入。",
                }
            allowed_numbers.update(extract_numeric_decimals(ev.quote))
            norm_ev_u = normalize_unit_name(ev.unit)
            if norm_ev_u in _MONETARY_UNITS:
                seen_units.add(norm_ev_u)
            if ev.scope:
                seen_scopes.add(ev.scope)
            if ev.currency:
                seen_currencies.add(ev.currency)
        elif ref_id in calc_store.records:
            prev_calc = calc_store.records[ref_id]
            allowed_numbers.update(extract_numeric_decimals(prev_calc.result))
            norm_c_u = normalize_unit_name(prev_calc.unit)
            if norm_c_u in _MONETARY_UNITS:
                seen_units.add(norm_c_u)
        else:
            missing_ids.append(ref_id)

    if missing_ids:
        valid = list(evidence_store.items.keys()) + list(calc_store.records.keys())
        return {
            "status": "error",
            "error": f"未知的 source_evidence_ids: {missing_ids}；当前已注册的合法编号为: {valid}",
        }

    # 2. Ground raw variable values BEFORE any unit conversion
    raw_env: Dict[str, Decimal] = {}
    ungrounded_vars: List[str] = []
    for var_name, raw_val in variables.items():
        if not str(var_name).isidentifier():
            return {"status": "error", "error": f"Invalid variable name: {var_name!r}"}
        cleaned = str(raw_val).replace(",", "").replace("%", "").strip()
        try:
            d_val = Decimal(cleaned)
        except InvalidOperation:
            return {"status": "error", "error": f"Variable '{var_name}'={raw_val!r} is not a valid number"}

        norm = d_val.normalize()
        if abs(norm) not in _SCALING_CONSTANTS and norm not in allowed_numbers and abs(norm) not in allowed_numbers:
            ungrounded_vars.append(f"{var_name}={raw_val}")
        raw_env[var_name] = d_val

    if ungrounded_vars:
        return {
            "status": "error",
            "error": (
                f"原文数字回验失败！变量 {ungrounded_vars} 未在所引用的证据 {source_evidence_ids} 原文中逐字出现。"
                "请直接传入证据原文中的原始数字（如需转换金额单位，请传入 variable_units 交由系统自动换算）。"
            ),
        }

    # 3. Deterministic table-driven unit alignment & anti-manual-scale guard
    env: Dict[str, Decimal] = dict(raw_env)
    conversion_notes: List[str] = []

    if variable_units:
        if not isinstance(variable_units, dict):
            return {"status": "error", "error": "variable_units must be an object mapping variable_name -> unit"}
        norm_var_units: Dict[str, str] = {}
        for k, u in variable_units.items():
            if k not in env:
                return {"status": "error", "error": f"variable_units key '{k}' is not in variables"}
            nu = normalize_unit_name(u)
            if nu not in UNITS:
                return {
                    "status": "error",
                    "error": f"不支持的单位 '{u}'（支持：{list(UNITS.keys())}）",
                }
            norm_var_units[k] = nu

        needs_conversion = False
        if target_unit in _MONETARY_UNITS:
            needs_conversion = any(
                nu in _MONETARY_UNITS and nu != target_unit for nu in norm_var_units.values()
            )
        elif len({nu for nu in norm_var_units.values() if nu in _MONETARY_UNITS}) > 1:
            needs_conversion = True

        if needs_conversion and _MANUAL_SCALE_RE.search(expr):
            return {
                "status": "error",
                "error": (
                    "你已提供 variable_units，系统会自动将变量精确换算至目标单位；"
                    "请勿在 expression 中重复书写 1000 / 100000 / 100000000 等进制换算常数，只保留纯业务公式（如 'round(a - b, 2)'）。"
                ),
            }

        if target_unit in _MONETARY_UNITS:
            for k, nu in norm_var_units.items():
                if nu in _MONETARY_UNITS and nu != target_unit:
                    converted = env[k] * UNITS[nu] / UNITS[target_unit]
                    conversion_notes.append(f"{k}: {raw_env[k]}{nu} -> {converted.normalize()}{target_unit}")
                    env[k] = converted
        elif len({nu for nu in norm_var_units.values() if nu in _MONETARY_UNITS}) > 1:
            # Align mixed monetary units to base '元' for ratios / percentages
            for k, nu in norm_var_units.items():
                if nu in _MONETARY_UNITS and nu != "元":
                    converted = env[k] * UNITS[nu]
                    conversion_notes.append(f"{k}: {raw_env[k]}{nu} -> {converted.normalize()}元")
                    env[k] = converted
    else:
        # Guard: model didn't pass variable_units, check if it's trying manual unit conversion!
        if target_unit in _MONETARY_UNITS and seen_units and (
            len(seen_units) > 1 or next(iter(seen_units)) != target_unit
        ):
            return {
                "status": "error",
                "error": (
                    f"检测到引用证据的金额单位 {sorted(seen_units)} 与目标输出单位 '{target_unit}' 不一致！"
                    f"为防止中英文进制换算错误（如 1 亿元 = 100,000 千元），严禁手写换算常数；"
                    f"请补充传入 `variable_units` 参数指明各变量的原文单位（例如 {{'{next(iter(variables))}': '{next(iter(seen_units))}'}}），"
                    f"并在 `expression` 中移除手写换算系数，由计算器自动精确换算为 '{target_unit}'。"
                ),
            }
        if len(seen_units) > 1:
            return {
                "status": "error",
                "error": (
                    f"检测到引用证据包含多种不同金额单位 {sorted(seen_units)}！"
                    "请传入 `variable_units` 指明每个变量的原始单位，由系统自动统一后再计算。"
                ),
            }

    # 4. Evaluate restricted AST with Decimal precision
    try:
        tree = ast.parse(expr, mode="eval")
        if sum(1 for _ in ast.walk(tree)) > _MAX_AST_NODES:
            raise SafeCalcError("Expression AST too complex")
        result_val = _eval_decimal_ast(tree, env)
    except DivisionByZero:
        return {"status": "error", "error": "Division by zero in expression"}
    except (SyntaxError, SafeCalcError, InvalidOperation) as exc:
        return {"status": "error", "error": f"Calculator error: {exc}"}

    # 5. Scope / Currency consistency warnings
    warnings: List[str] = []
    if len(seen_scopes) > 1:
        warnings.append(f"引用证据混用了不同报表口径 {sorted(seen_scopes)}（合并 vs 母公司），请确认题目要求！")
    if len(seen_currencies) > 1:
        warnings.append(f"引用证据包含不同币种 {sorted(seen_currencies)}，不可直接混合加减！")

    warning_text = "；".join(warnings) if warnings else None
    plain_res, formatted_res = _format_decimal(result_val, target_unit or unit or "")

    rendered_expr = expr
    for k in sorted(env.keys(), key=len, reverse=True):
        val_disp = format(env[k].normalize(), "f")
        rendered_expr = re.sub(rf"\b{re.escape(k)}\b", val_disp, rendered_expr)
    formula_rendered = f"{rendered_expr} = {plain_res} {target_unit or unit}".strip()
    if conversion_notes:
        formula_rendered += f" [自动换算: {'; '.join(conversion_notes)}]"

    clean_refs = [str(r).strip().strip("[]") for r in source_evidence_ids]
    rec = calc_store.add(
        expression=expr,
        variables={k: str(v) for k, v in variables.items()},
        result=plain_res,
        formatted=formatted_res,
        formula_rendered=formula_rendered,
        unit=target_unit or unit or "",
        description=description or "",
        source_evidence_ids=clean_refs,
        unit_check_warning=warning_text,
    )
    return {
        "status": "ok",
        "calc_id": rec.calc_id,
        "result": rec.result,
        "formatted": rec.formatted,
        "formula_rendered": rec.formula_rendered,
        "unit_conversions": conversion_notes,
        "source_evidence_ids": rec.source_evidence_ids,
        "unit_check_warning": rec.unit_check_warning,
    }
