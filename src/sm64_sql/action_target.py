"""Resolve the ``ACT_*`` values a transition's target expression can take.

Most transitions name their destination at the call site
(``set_mario_action(m, ACT_JUMP, 0)``). The rest compute it: a forwarded
parameter, a local picked by a few ``if``s, a ternary, a helper's return value, a
knockback table, or a field of a landing table passed by address. This follows
those shapes through the C, so each one resolves to the literals it can be.

It over-approximates like the call graph does: every assignment to a local and
every row of a table counts. A caller's literal is only ever attributed to that
caller (``Target.function``), so a helper shared by many actions does not mix
their destinations. What cannot be followed resolves to nothing and stays in the
audit residue.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from sm64_sql.c_parse import (
    Call,
    Func,
    find_descendant,
    function_name,
    get_parser,
    guard_conditions,
    iter_nodes,
)

_MAX_DEPTH = 8  # a chain of helpers longer than this is a cycle


@dataclass(frozen=True)
class Target:
    """One action a target expression can be, and where that is written."""

    action: str
    function: str  # the function whose reachability the transition belongs to
    condition: Optional[str]
    file: str
    line: int
    guards: Tuple[str, ...]  # every guard on the way here, innermost first


@dataclass
class _Frame:
    """A function being looked into; ``call``/``parent`` are set when it was
    entered from a known call site, so its parameters are known."""

    func: Func
    call: Optional[Call] = None
    parent: Optional["_Frame"] = None

    @property
    def owner(self) -> Func:
        return self.parent.owner if self.parent is not None else self.func


def _parse_expression(text: str) -> Optional[Any]:
    tree = get_parser().parse(f"void f(void) {{ x = {text}; }}".encode())
    assignment = find_descendant(tree.root_node, "assignment_expression")
    return assignment.child_by_field_name("right") if assignment else None


def _guarded(site: Call, guards: List[str]) -> Call:
    """The same site, under more guards."""
    return Call(site.callee, site.args, site.line, site.condition, site.guards + guards)


class TargetResolver:
    def __init__(
        self, funcs: Dict[str, Func], trees: List[Any], action_names: Set[str]
    ) -> None:
        self.funcs = funcs
        self.action_names = action_names
        self.callers: Dict[str, List[Tuple[Func, Call]]] = {}
        for fn in funcs.values():
            for call in fn.calls:
                self.callers.setdefault(call.callee, []).append((fn, call))
        self.bodies: Dict[str, Any] = {}
        self.struct_fields: Dict[str, List[str]] = {}
        self.tables: Dict[str, Tuple[Optional[str], Any]] = {}  # name -> (struct, init)
        for tree in trees:
            self._index(tree)

    def _index(self, tree: Any) -> None:
        for node in tree.root_node.children:
            if node.type == "function_definition":
                name = function_name(node)
                body = node.child_by_field_name("body")
                if name is not None and body is not None:
                    self.bodies.setdefault(name, body)
                continue
            for struct in iter_nodes(node, "struct_specifier"):
                name_node = struct.child_by_field_name("name")
                body = struct.child_by_field_name("body")
                if name_node is None or body is None:
                    continue
                self.struct_fields[name_node.text.decode()] = [
                    ident.text.decode()
                    for decl in body.named_children
                    if decl.type == "field_declaration"
                    for ident in iter_nodes(decl, "field_identifier")
                ]
            if node.type != "declaration":
                continue
            declarator = node.child_by_field_name("declarator")
            if declarator is None or declarator.type != "init_declarator":
                continue
            ident = find_descendant(
                declarator.child_by_field_name("declarator"), "identifier"
            )
            init = declarator.child_by_field_name("value")
            if ident is None or init is None or init.type != "initializer_list":
                continue
            ctype = node.child_by_field_name("type")
            struct_name = None
            if ctype is not None and ctype.type == "struct_specifier":
                tag = ctype.child_by_field_name("name")
                struct_name = tag.text.decode() if tag is not None else None
            self.tables[ident.text.decode()] = (struct_name, init)

    # --- public ----------------------------------------------------------------

    def resolve(self, fn: Func, call: Call, text: str) -> List[Target]:
        """The actions ``text`` can be at ``call``, a transition site in ``fn``."""
        return self._dedupe(self._text(text, _Frame(fn), call, 0))

    def resolve_callback(
        self, fn: Func, call: Call, text: str, setters: Set[str]
    ) -> List[Target]:
        """As ``resolve``, for a site that calls a function-pointer parameter.

        Only the callers that pass a transition setter count:
        ``setAPressAction(m, landingAction->aPressedAction, 0)`` is a transition
        for the landings that pass ``set_jumping_action``.
        """
        found: List[Target] = []
        if call.callee in fn.params:
            idx = fn.params.index(call.callee)
            for caller, site in self.callers.get(fn.name, ()):
                if idx < len(site.args) and site.args[idx] in setters:
                    frame = _Frame(fn, site, _Frame(caller))
                    found += self._text(text, frame, _guarded(call, site.guards), 0)
        return self._dedupe(found)

    # --- expression shapes -----------------------------------------------------

    @staticmethod
    def _dedupe(targets: List[Target]) -> List[Target]:
        seen: Set[Tuple[str, str, Tuple[str, ...]]] = set()
        out: List[Target] = []
        for target in targets:
            key = (target.action, target.function, target.guards)
            if key not in seen:
                seen.add(key)
                out.append(target)
        return out

    def _text(self, text: str, frame: _Frame, site: Call, depth: int) -> List[Target]:
        node = _parse_expression(text)
        return [] if node is None else self._node(node, frame, site, depth)

    def _node(self, node: Any, frame: _Frame, site: Call, depth: int) -> List[Target]:
        if depth > _MAX_DEPTH:
            return []
        text = node.text.decode()
        if node.type == "identifier":
            return self._identifier(text, frame, site, depth)
        if node.type == "conditional_expression":
            found: List[Target] = []
            test = node.child_by_field_name("condition").text.decode()
            if test.startswith("(") and test.endswith(")"):
                test = test[1:-1].strip()
            for side, guard in (("consequence", test), ("alternative", f"!({test})")):
                branch = node.child_by_field_name(side)
                if branch is not None:
                    branch_site = _guarded(site, [guard])
                    found += self._node(branch, frame, branch_site, depth + 1)
            return found
        if node.type in ("parenthesized_expression", "cast_expression"):
            inner = node.child_by_field_name("value") or node.named_children[-1]
            return self._node(inner, frame, site, depth + 1)
        if node.type == "call_expression":
            return self._call(node, frame, site, depth)
        if node.type == "subscript_expression":
            base = find_descendant(node, "identifier")
            table = self.tables.get(base.text.decode()) if base is not None else None
            if table is None:
                return []
            return [
                self._literal(ident.text.decode(), frame, site)
                for ident in iter_nodes(table[1], "identifier")
                if ident.text.decode() in self.action_names
            ]
        if node.type == "field_expression":
            return self._field(node, frame, site, depth)
        return []

    def _literal(self, action: str, frame: _Frame, site: Call) -> Target:
        owner = frame.owner
        return Target(
            action,
            owner.name,
            site.condition,
            owner.file,
            site.line,
            tuple(site.guards),
        )

    def _identifier(
        self, name: str, frame: _Frame, site: Call, depth: int
    ) -> List[Target]:
        if name in self.action_names:
            return [self._literal(name, frame, site)]
        if name in frame.func.params:
            found: List[Target] = []
            for arg, outer, outer_site in self._arguments(name, frame):
                arg_site = _guarded(outer_site, site.guards)
                found += self._text(arg, outer, arg_site, depth + 1)
            return found
        return self._local(name, frame, site, depth)

    def _arguments(self, param: str, frame: _Frame) -> List[Tuple[str, _Frame, Call]]:
        """What each caller passes for ``param`` (the one caller, if known)."""
        idx = frame.func.params.index(param)
        sites = (
            [(frame.parent, frame.call)]
            if frame.parent is not None and frame.call is not None
            else [(_Frame(c), s) for c, s in self.callers.get(frame.func.name, ())]
        )
        return [(s.args[idx], outer, s) for outer, s in sites if idx < len(s.args)]

    def _local(self, name: str, frame: _Frame, site: Call, depth: int) -> List[Target]:
        """Everything a local variable is initialized or assigned to."""
        body = self.bodies.get(frame.func.name)
        if body is None:
            return []
        found: List[Target] = []
        for kind, left_field, right_field in (
            ("init_declarator", "declarator", "value"),
            ("assignment_expression", "left", "right"),
        ):
            for node in iter_nodes(body, kind):
                left = node.child_by_field_name(left_field)
                right = node.child_by_field_name(right_field)
                if left is None or right is None or left.text.decode() != name:
                    continue
                guards = guard_conditions(node)
                written = Call(
                    "=",
                    [],
                    # Inside a helper, the transition is still the caller's line.
                    site.line if frame.parent else node.start_point[0] + 1,
                    guards[0] if guards else site.condition,
                    guards + site.guards,
                )
                found += self._node(right, frame, written, depth + 1)
        return found

    def _call(self, node: Any, frame: _Frame, site: Call, depth: int) -> List[Target]:
        """What a helper can return, when called from here."""
        name = node.child_by_field_name("function").text.decode()
        body = self.bodies.get(name)
        if body is None or name not in self.funcs:
            return []
        args = [
            child.text.decode()
            for child in node.child_by_field_name("arguments").named_children
            if child.type != "comment"
        ]
        inner = _Frame(
            self.funcs[name],
            Call(name, args, site.line, site.condition, site.guards),
            frame,
        )
        found: List[Target] = []
        for ret in iter_nodes(body, "return_statement"):
            value = next((c for c in ret.named_children if c.type != "comment"), None)
            if value is not None:
                found += self._node(value, inner, site, depth + 1)
        return found

    def _field(self, node: Any, frame: _Frame, site: Call, depth: int) -> List[Target]:
        """``landingAction->endAction``: a field of a table passed by address."""
        base = node.child_by_field_name("argument")
        field = node.child_by_field_name("field")
        if base is None or field is None or base.type != "identifier":
            return []
        if base.text.decode() not in frame.func.params:
            return []
        found: List[Target] = []
        for arg, outer, outer_site in self._arguments(base.text.decode(), frame):
            if not arg.startswith("&"):
                continue
            struct_name, init = self.tables.get(arg[1:].strip(), (None, None))
            fields = self.struct_fields.get(struct_name or "", [])
            if init is None or field.text.decode() not in fields:
                continue
            values = [c for c in init.named_children if c.type != "comment"]
            idx = fields.index(field.text.decode())
            if idx < len(values) and values[idx].text.decode() in self.action_names:
                guarded = Call(
                    "",
                    [],
                    outer_site.line,
                    site.condition,
                    site.guards + outer_site.guards,
                )
                found.append(self._literal(values[idx].text.decode(), outer, guarded))
        return found
