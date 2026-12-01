"""Compile only bounded scalar arithmetic. Candidate text is never imported as a module."""

import ast
import json
import math
from pathlib import Path
import sys


SIGNATURES = {
    "cabinet": ("t1 t2 t3 q1 q2 q3 fleet_max memory".split(), 6),
    "tower": ("fan1 fan2 setpoint wetbulb fleet_max fleet_mean memory".split(), 2),
}
FUNCTIONS = {"min": min, "max": max, "abs": abs, "round": lambda x: float(round(x))}
EXPRESSIONS = (ast.BinOp, ast.UnaryOp, ast.IfExp, ast.Compare, ast.BoolOp, ast.Call, ast.Load, ast.Name,
               ast.Constant, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.USub, ast.UAdd, ast.Lt, ast.LtE,
               ast.Gt, ast.GtE, ast.Eq, ast.NotEq, ast.And, ast.Or, ast.Not)


def check_expression(expr, names):
    for node in ast.walk(expr):
        if not isinstance(node, EXPRESSIONS):
            raise ValueError("策略表达式仅支持标量算术、比较和条件选择")
        if isinstance(node, ast.Call):
            if (not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS or node.keywords
                    or not node.args or (node.func.id in ("abs", "round") and len(node.args) != 1)):
                raise ValueError("仅允许 min/max/abs/round 的数值调用")
        if isinstance(node, ast.Name) and node.id not in names and node.id not in FUNCTIONS:
            raise ValueError(f"未声明的输入 {node.id}")
        if isinstance(node, ast.Constant):
            if type(node.value) not in (int, float) or not math.isfinite(float(node.value)):
                raise ValueError("仅允许有限数值常量")
            node.value = float(node.value)
    # Function objects may appear only as the callee, never as operands or outputs.
    callees = {id(n.func) for n in ast.walk(expr) if isinstance(n, ast.Call)}
    if any(isinstance(n, ast.Name) and n.id in FUNCTIONS and id(n) not in callees for n in ast.walk(expr)):
        raise ValueError("内置函数仅可用于数值调用")


def load_functions(path):
    if Path(path).stat().st_size > 32_768:
        raise ValueError("控制器超过 32 KiB")
    tree = ast.parse(Path(path).read_text(encoding="utf-8-sig"))
    if len(list(ast.walk(tree))) > 2048 or len(tree.body) != 2:
        raise ValueError("需要两个有限长度的数值控制函数")
    seen = set()
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name not in SIGNATURES or fn.name in seen:
            raise ValueError("仅可定义 cabinet 和 tower")
        seen.add(fn.name)
        params, outputs = SIGNATURES[fn.name]
        expected = ast.parse(f"def f({', '.join(params)}): pass").body[0].args
        if ast.dump(fn.args) != ast.dump(expected) or fn.decorator_list or fn.returns or getattr(fn, "type_params", []):
            raise ValueError("控制函数签名必须与初始策略一致")
        names = set(params)
        for line in fn.body[:-1]:
            if (not isinstance(line, ast.Assign) or len(line.targets) != 1 or not isinstance(line.targets[0], ast.Name)
                    or line.targets[0].id in FUNCTIONS):
                raise ValueError("函数体只接受局部数值赋值和末尾返回值")
            check_expression(line.value, names)
            names.add(line.targets[0].id)
        last = fn.body[-1]
        if not isinstance(last, ast.Return) or not isinstance(last.value, ast.Tuple) or len(last.value.elts) != outputs:
            raise ValueError(f"{fn.name} 须返回 {outputs} 个数值")
        for expr in last.value.elts:
            check_expression(expr, names)
    scope = {"__builtins__": {}, **FUNCTIONS}
    exec(compile(tree, "<numeric policy>", "exec"), scope)
    return scope["cabinet"], scope["tower"]


class NumericController:
    def __init__(self, path):
        self.cabinet, self.tower = load_functions(path)
        self.memory = [0.] * 5
        self.tower_memory = 0.

    def decide(self, observation):
        names = [f"cdu-cabinet-{i}" for i in range(1, 6)]
        rows = [observation[name] for name in names]
        temps = [[(v + 1) * 50 for v in row[:3]] for row in rows]
        peak = max(map(max, temps))
        result = {}
        for i, name in enumerate(names):
            values = self.cabinet(*temps[i], *rows[i][3:], peak, self.memory[i])
            supply, pressure, v1, v2, v3, memory = map(float, values)
            if not math.isfinite(memory):
                raise ValueError("机柜记忆须为有限数值")
            self.memory[i] = memory
            result[name] = {"top-level": [(supply - 30) / 10, (pressure - 31.5) / 6.5], "valve-level": [v1, v2, v3]}
        mean = sum(sum(row) for row in temps) / 15
        index, memory = self.tower(*observation["cooling-tower-1"], peak, mean, self.tower_memory)
        if not math.isfinite(memory) or not float(index).is_integer():
            raise ValueError("冷却塔必须返回整数档位与有限记忆")
        self.tower_memory = float(memory)
        result["cooling-tower-1"] = int(index)
        return result


if __name__ == "__main__":
    controller = NumericController(sys.argv[1])
    print('{"ready":true}', flush=True)
    for line in sys.stdin:
        reply = controller.decide(json.loads(line))
        print(json.dumps(reply, separators=(",", ":"), allow_nan=False), flush=True)
