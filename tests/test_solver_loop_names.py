"""A loop variable must not overwrite a value its function still reads after the loop.

Python loops have no scope of their own. In the solver set-up, inner loops reusing an enclosing name once
silently changed cover constraints. This guard reads the domain modules, where the solver and its evaluators live.
"""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _names(target):
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for item in target.elts:
            yield from _names(item)
    elif isinstance(target, ast.Starred):
        yield from _names(target.value)


def _events(function):
    """Bindings, reads and loops of the function's own scope, in source order."""
    found = [((function.lineno, -1), arg.arg, 'bind', None) for arg in (
        *function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs,
        function.args.vararg, function.args.kwarg) if arg is not None]

    def visit(node, hidden):
        if isinstance(node, SCOPES):
            return
        if isinstance(node, COMPREHENSIONS):
            hidden = hidden | {name for generator in node.generators for name in _names(generator.target)}
        if isinstance(node, ast.Name) and node.id not in hidden:
            found.append(((node.lineno, node.col_offset), node.id,
                          'read' if isinstance(node.ctx, ast.Load) else 'bind', None))
        if isinstance(node, (ast.For, ast.AsyncFor)):
            found.extend(((node.lineno, node.col_offset), name, 'loop', node) for name in _names(node.target))
            for child in (node.iter, *node.body, *node.orelse):
                visit(child, hidden)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, hidden)

    for statement in function.body:
        visit(statement, frozenset())
    return sorted(found, key=lambda row: row[0])


def overwritten_loop_names(source, path='<source>'):
    """Loops that rebind a name holding a live value (an earlier binding or an enclosing loop's variable) when the
    next use after the loop reads it. Sequential loops over one name and later reassignment are fine."""
    found = []
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        events = _events(function)
        for index, (start, name, kind, loop) in enumerate(events):
            if kind != 'loop':
                continue
            end = (loop.end_lineno, loop.end_col_offset)
            live = any(other == name and (row_kind == 'bind' or (row_kind == 'loop'
                       and (earlier.end_lineno, earlier.end_col_offset) > start))
                       for _, other, row_kind, earlier in events[:index])
            later = [row_kind for position, other, row_kind, _ in events if other == name and position > end]
            if live and later[:1] == ['read']:
                found.append(f'{path}:{loop.lineno} {function.name}: loop variable {name!r}')
    return found


def test_domain_loops_do_not_overwrite_a_name_read_after_the_loop():
    found = [finding for path in sorted((ROOT / 'packages' / 'domain').glob('*.py'))
             for finding in overwritten_loop_names(path.read_text(encoding='utf-8'), path.relative_to(ROOT))]
    assert found == [], 'Rename these loop variables:\n' + '\n'.join(found)


def test_guard_finds_overwritten_enclosing_names_and_allows_reuse():
    source = '''
def nested(intervals, other, out):
    for a, b in intervals:
        for a, b in other:
            out.append(a)
        out.append((a, b))

def enclosing(rows):
    key = rows[0]
    for key in rows[1:]:
        pass
    return key

def parameter(shift, shifts):
    for shift in shifts:
        pass
    return shift

def allowed(rows, more):
    for row in rows:
        pass
    for row in more:
        print(row)
    total = 0
    for total in rows:
        pass
    total = 1
    return [row for row in rows], total, lambda row: row
'''
    assert overwritten_loop_names(source) == [
        '<source>:4 nested: loop variable \'a\'', '<source>:4 nested: loop variable \'b\'',
        '<source>:10 enclosing: loop variable \'key\'', '<source>:15 parameter: loop variable \'shift\'']
