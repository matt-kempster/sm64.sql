"""Extract Mario's action state machine from ``src/game/``.

Mario is a state machine: at any moment he is in one *action* (``ACT_WALKING``,
``ACT_LONG_JUMP``, ...) and a frame of that action can transition him to another
by calling ``set_mario_action(m, ACT_*, arg)`` (or one of a few sibling setters).
The action constants and their bit-packed group/flags are declared in
``include/sm64.h``; each action runs a handler ``act_*`` selected by a ``switch``
in the per-group dispatcher ``mario_execute_*_action``; and the transitions live,
unnamed, inside those handlers and the helpers they call. This mines all three:

- **Nodes** -- every ``ACT_*`` constant, with its group and flags decoded from the
  numeric value (the masks/groups/flags themselves are not actions and are
  skipped). The handler ``act_*`` is read from the dispatcher ``switch``, which is
  authoritative: it handles shared handlers and fall-through cases that a
  name-convention guess would miss.
- **Edges** -- ``mario_action_call`` is the backbone: from each action's handler
  we follow the static call graph (via the shared ``reachable`` walk) through
  Mario's action code, and every call to a transition *setter* is recorded,
  attributed to the action(s) that reach it. The setters that take the
  destination as an argument are leaves (the relation vocabulary); the
  fixed-target helpers (``set_steep_jump_action`` -> ``ACT_STEEP_JUMP`` etc.) are
  recursed into, so the literal ``set_mario_action(ACT_*)`` inside their bodies
  produces the edge with no special-casing.

The resolved edges (``mario_transition``) and the audit residue
(``mario_action_call_unclassified`` -- transition sites whose target we cannot pin
to a literal action) are SQL views over the backbone, exactly as
``behavior_call`` feeds ``behavior_calls_*``. Computed targets are resolved by
``action_target``. Actions set from outside any handler (an object Mario touches,
a warp) have no source action and go to ``mario_action_entry``.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sm64_sql.action_target import TargetResolver
from sm64_sql.c_parse import (
    Call,
    Func,
    case_label,
    collect_calls,
    find_descendant,
    function_name,
    function_params,
    functions_from_tree,
    guard_conditions,
    iter_nodes,
    parse_tree,
    reachable,
)

# The action state machine lives in mario.c (the setters + shared helpers) and
# the seven per-group action files (the handlers + their dispatchers).
MARIO_SUBDIR = ("src", "game")
MARIO_FILES = (
    "mario.c",
    "mario_actions_stationary.c",
    "mario_actions_moving.c",
    "mario_actions_airborne.c",
    "mario_actions_submerged.c",
    "mario_actions_cutscene.c",
    "mario_actions_automatic.c",
    "mario_actions_object.c",
)
# Files the handlers call into for shared helpers (mario_update_quicksand,
# mario_check_object_grab). interaction.c also holds the interact_* functions that
# change Mario's action from outside any handler: see mario_action_entry.
HELPER_FILES = ("mario_step.c", "interaction.c")
# Changes Mario's action from outside (warps, credits), and is not handler code.
OUTSIDE_FILES = ("level_update.c",)
# Shared step helpers whose *return value* is gated by an argument flag (e.g.
# perform_air_step returns AIR_STEP_GRABBED_CEILING only when the caller's
# stepArg has AIR_STEP_CHECK_HANG). Scanned only to learn that flag->result
# contract; not added to the reachability walk.
MARIO_STEP_FILES = ("mario_step.c",)

# Setters that take the destination action as an explicit argument (index 1 --
# after the MarioState* receiver). These are the leaf transition vocabulary:
# reachability does not recurse into them, the edge is read from the call site.
TRANSITION_SETTERS = frozenset(
    {
        "set_mario_action",
        "drop_and_set_mario_action",
        "hurt_and_set_mario_action",
        "set_jumping_action",
    }
)
# set_mario_action dispatches through these per-group helpers; they (and the
# public setters above) are kept out of the recursion set so the engine-internal
# landing remaps inside them are not misattributed to every calling action.
_SETTER_INTERNALS = frozenset(
    {
        "set_mario_action_airborne",
        "set_mario_action_moving",
        "set_mario_action_submerged",
        "set_mario_action_cutscene",
    }
)
# A few places write the field directly instead of calling a setter. They are
# recorded like a setter call, with this in place of the setter's name.
ACTION_WRITE = "m->action ="
_ACTION_ARG = 1  # set_mario_action(m, ACT_*, ...) -- the action is the 2nd arg
_ZERO_STATE = "ACT_UNINITIALIZED"  # the value 0: no state, so never a destination

# include/sm64.h declarations. An action is "#define ACT_X 0x........"; the
# masks/groups/flags use a different shape (a (1<<n) / (n<<6) expression, or a
# name ending in _MASK) and are filtered out as non-actions.
_ACT_DEF = re.compile(r"^#define\s+(ACT_\w+)\s+(0x[0-9A-Fa-f]+)\b", re.MULTILINE)
_FLAG_DEF = re.compile(
    r"#define\s+ACT_FLAG_(\w+)\s+(?:/\*.*?\*/\s*)?\(1\s*<<\s*(\d+)\)"
)
_GROUP_DEF = re.compile(
    r"#define\s+ACT_GROUP_(\w+)\s+(?:/\*.*?\*/\s*)?\((\d+)\s*<<\s*6\)"
)
_ACT_GROUP_MASK = 0x1C0


@dataclass
class SM64MarioAction:
    """One Mario action: a node in the state machine."""

    action_name: str  # ACT_* (joins as the key)
    id: str  # the 32-bit value, e.g. 0x0C400201
    group_name: Optional[str]  # STATIONARY / MOVING / ... / OBJECT, from the bits
    flags_json: str  # JSON array of the ACT_FLAG_* names set in the value
    handler: Optional[str]  # the act_* function the dispatcher runs (else NULL)
    file: Optional[str]  # repo-relative file the handler is defined in
    line: Optional[int]  # 1-based line of the handler definition


@dataclass
class SM64MarioActionCall:
    """One transition-setter call, attributed to a source action by reachability.

    ``target`` is the raw action argument: a literal ``ACT_*`` for a resolved
    edge (see the mario_transition view), or a computed / forwarded expression.
    Those go to mario_action_data_transition if they resolve, and stay in the
    audit residue (mario_action_call_unclassified) if not."""

    action_name: str  # source ACT_* (joins mario_action), via reachability
    function: str  # the C function the call sits in
    seq: int  # 0-based position of the call within that function
    call: str  # the setter, e.g. set_mario_action
    target: Optional[str]  # the action argument (ACT_* literal, or an expression)
    condition: Optional[str]  # the enclosing if-guard (the trigger), if any
    args: str  # comment-stripped, comma-joined arguments
    args_json: str  # JSON array of the top-level arguments
    file: str  # repo-relative path of the definition (clickable provenance)
    line: int  # 1-based line of the call site
    gated_by: Optional[str] = None  # flag the source never passes -> edge refuted
    resolved: bool = True  # target is a literal, or resolves to one (else residue)


@dataclass
class SM64MarioActionDataTransition:
    """A transition whose destination is computed, resolved to a literal action
    (what the literal-only mario_transition view cannot see). See action_target:
    a forwarded parameter (``common_air_action_step(m, ACT_JUMP_LAND, ...)``), a
    ternary, a local, a helper's return value, or a field of a landing table
    (``landingAction->endAction``). Each is attributed only to the actions that
    reach the place its literal comes from.

    ACT_BEGIN_SLIDING is not a state: set_mario_action turns it into a concrete
    slide. Those remaps are the rows whose source is ``set_mario_action``."""

    action_name: str  # source ACT_* (joins mario_action), via reachability
    to_action: str  # the resolved destination ACT_* (joins mario_action)
    source: str  # "expr" (a ternary), else the expression it was resolved from
    condition: Optional[str]  # the enclosing if-guard at the resolved site, if any
    function: str  # the C function the transition was resolved at
    file: str
    line: int
    gated_by: Optional[str] = None  # flag the source fails -> edge refuted


@dataclass
class SM64MarioActionEntry:
    """An action set from outside any action's handler: by an object Mario
    touches, a warp, the floor he stands on, the credits.

    There is no source action to attribute it to -- a tornado can grab Mario out
    of nearly anything -- so it is an entry to ``to_action`` rather than an edge."""

    to_action: str  # the ACT_* entered (joins mario_action)
    origin: str  # "interaction" (an INTERACT_* handler) or the file's stem
    trigger: Optional[str]  # the INTERACT_* type, or the switch case it is under
    condition: Optional[str]  # the enclosing if-guard, if any
    function: str  # the C function that sets it
    call: str  # the setter
    target: str  # the action argument as written
    file: str
    line: int


@dataclass
class ParsedMarioActions:
    actions: List[SM64MarioAction]
    calls: List[SM64MarioActionCall]
    data_transitions: List[SM64MarioActionDataTransition]
    entries: List[SM64MarioActionEntry]


def _parse_action_constants(
    header: str,
) -> Tuple[List[Tuple[str, int]], Dict[int, str], List[Tuple[str, int]]]:
    """Read include/sm64.h into (actions, group_by_value, flag_bits).

    actions: (name, value) for every real ACT_* constant.
    group_by_value: (value & ACT_GROUP_MASK) -> group name (STATIONARY, ...).
    flag_bits: (flag name, bit) for every ACT_FLAG_*, sorted by bit.
    """
    group_by_value = {int(v) << 6: name for name, v in _GROUP_DEF.findall(header)}
    flag_bits = sorted(
        ((name, int(bit)) for name, bit in _FLAG_DEF.findall(header)),
        key=lambda nb: nb[1],
    )
    actions: List[Tuple[str, int]] = []
    for name, value in _ACT_DEF.findall(header):
        if name.endswith("_MASK") or name.startswith(("ACT_FLAG_", "ACT_GROUP_")):
            continue
        actions.append((name, int(value, 16)))
    return actions, group_by_value, flag_bits


def _action_nodes(
    actions: List[Tuple[str, int]],
    group_by_value: Dict[int, str],
    flag_bits: List[Tuple[str, int]],
    handlers: Dict[str, str],
    funcs: Dict[str, Func],
) -> List[SM64MarioAction]:
    nodes: List[SM64MarioAction] = []
    for name, value in actions:
        group = group_by_value.get(value & _ACT_GROUP_MASK) if value else None
        flags = [flag for flag, bit in flag_bits if value & (1 << bit)]
        handler = handlers.get(name)
        fn = funcs.get(handler) if handler else None
        nodes.append(
            SM64MarioAction(
                action_name=name,
                id=f"0x{value:08X}",
                group_name=group,
                flags_json=json.dumps(flags),
                handler=handler,
                file=fn.file if fn else None,
                line=fn.line if fn else None,
            )
        )
    return sorted(nodes, key=lambda a: a.id)


def _handlers_from_switch(node, handlers: Dict[str, str]) -> None:
    """Fill ACT_* -> act_* from a mario_execute_*_action dispatcher switch.

    A bare ``case ACT_X:`` with no body falls through to the next case's handler,
    so labels are accumulated until a case that actually calls an ``act_*``.
    """
    switch = find_descendant(node, "switch_statement")
    body = switch.child_by_field_name("body") if switch is not None else None
    if body is None:
        return
    pending: List[str] = []
    for case in body.named_children:
        if case.type != "case_statement":
            continue
        value = case.child_by_field_name("value")
        if value is None:  # default:
            pending = []
            continue
        label = value.text.decode()
        has_body = len([c for c in case.named_children if c.type != "comment"]) > 1
        if not has_body:
            pending.append(label)  # fall-through to the next case
            continue
        handler = next(
            (c.callee for c in collect_calls(case) if c.callee.startswith("act_")),
            None,
        )
        if handler is not None:
            for lbl in pending:
                handlers[lbl] = handler
            handlers[label] = handler
        pending = []


def _dispatch_handlers(trees: List) -> Dict[str, str]:
    handlers: Dict[str, str] = {}

    def visit(node) -> None:
        if node.type == "function_definition":
            name = function_name(node)
            if name and name.startswith("mario_execute_") and name.endswith("_action"):
                _handlers_from_switch(node, handlers)
            return  # C has no nested function definitions
        for child in node.children:
            visit(child)

    for tree in trees:
        visit(tree.root_node)
    return handlers


def _dispatcher_groups(trees: List) -> Dict[str, Set[str]]:
    """Map each mario_execute_*_action dispatcher to the ACT_* it dispatches.

    The dispatcher's switch labels are the whole group of actions that run that
    dispatcher's shared pre-switch cancels (check_common_*_cancels), so a cancel's
    transitions belong to every one of these actions.
    """
    groups: Dict[str, Set[str]] = {}

    def visit(node) -> None:
        if node.type == "function_definition":
            name = function_name(node)
            if name and name.startswith("mario_execute_") and name.endswith("_action"):
                labels: Set[str] = set()
                switch = find_descendant(node, "switch_statement")
                body = (
                    switch.child_by_field_name("body") if switch is not None else None
                )
                if body is not None:
                    for case in body.named_children:
                        if case.type != "case_statement":
                            continue
                        value = case.child_by_field_name("value")
                        if value is not None and value.text.decode().startswith("ACT_"):
                            labels.add(value.text.decode())
                groups[name] = labels
            return  # C has no nested function definitions
        for child in node.children:
            visit(child)

    for tree in trees:
        visit(tree.root_node)
    return groups


def _add_action_writes(funcs: Dict[str, Func], func_nodes: Dict[str, Any]) -> None:
    """Record direct ``m->action = ACT_X`` writes as transition sites.

    They follow the function's real calls, so those keep their ``seq``.
    """
    for name, node in func_nodes.items():
        if name not in funcs or name in TRANSITION_SETTERS | _SETTER_INTERNALS:
            continue
        for write in iter_nodes(node, "assignment_expression"):
            left = write.child_by_field_name("left")
            right = write.child_by_field_name("right")
            if left is None or right is None or left.text != b"m->action":
                continue
            guards = guard_conditions(write)
            funcs[name].calls.append(
                Call(
                    ACTION_WRITE,
                    ["m", right.text.decode()],
                    write.start_point[0] + 1,
                    guards[0] if guards else None,
                    guards,
                    case_label(write),
                )
            )


def _add_callback_calls(funcs: Dict[str, Func], recursion_set: Set[str]) -> None:
    """Let reachability follow a function passed to a helper that calls it.

    act_double_jump_land passes set_triple_jump_action to common_landing_cancels,
    which calls it through its setAPressAction parameter.
    """
    called_params = {
        name: {fn.params.index(c.callee) for c in fn.calls if c.callee in fn.params}
        for name, fn in funcs.items()
    }
    for fn in funcs.values():
        for call in list(fn.calls):
            for idx in called_params.get(call.callee, ()):
                if idx < len(call.args) and call.args[idx] in recursion_set:
                    fn.calls.append(
                        Call(call.args[idx], [], call.line, call.condition, call.guards)
                    )


def _is_transition(fn: Func, call: Call) -> bool:
    """Whether a call changes Mario's action: a setter, a direct write, or a call
    through a function-pointer parameter that is handed an action."""
    if call.callee in TRANSITION_SETTERS or call.callee == ACTION_WRITE:
        return True
    return call.callee in fn.params and len(call.args) > _ACTION_ARG


def _setter_remaps(
    func_nodes: Dict[str, Any],
    funcs: Dict[str, Func],
    handlers: Dict[str, str],
    action_names: Set[str],
) -> List[SM64MarioActionDataTransition]:
    """The states set_mario_action turns a pseudo-action into.

    ``case ACT_BEGIN_SLIDING: ... action = ACT_BUTT_SLIDE;`` in a setter internal.
    Only for actions with no handler: Mario is never actually *in* those, so the
    remap is where the transition really leads.
    """
    rows: List[SM64MarioActionDataTransition] = []
    for name in sorted(_SETTER_INTERNALS):
        node = func_nodes.get(name)
        if node is None or name not in funcs:
            continue
        for write in iter_nodes(node, "assignment_expression"):
            left = write.child_by_field_name("left")
            right = write.child_by_field_name("right")
            if left is None or right is None or left.text != b"action":
                continue
            to_action = right.text.decode()
            guards = guard_conditions(write)
            for label in (case_label(write) or "").split(" | "):
                if label not in action_names or label in handlers:
                    continue
                if to_action in action_names:
                    rows.append(
                        SM64MarioActionDataTransition(
                            label,
                            to_action,
                            "set_mario_action",
                            guards[0] if guards else None,
                            name,
                            funcs[name].file,
                            write.start_point[0] + 1,
                        )
                    )
    return rows


def _interaction_handlers(trees: List) -> Dict[str, List[str]]:
    """interact_* function -> the INTERACT_* types dispatched to it."""
    found: Dict[str, List[str]] = {}
    for tree in trees:
        for init in iter_nodes(tree.root_node, "initializer_list"):
            names = [c.text.decode() for c in init.named_children]
            if len(names) == 2 and names[0].startswith("INTERACT_"):
                found.setdefault(names[1], []).append(names[0])
    return found


def _entries(
    funcs: Dict[str, Func],
    func_actions: Dict[str, Set[str]],
    recursion_set: Set[str],
    excluded: Set[str],
    interactions: Dict[str, List[str]],
    resolver: TargetResolver,
) -> List[SM64MarioActionEntry]:
    """Every transition set by code no action's handler (or group) runs.

    The roots are the functions not attributed to any action; whatever helpers
    they share with the handlers are followed from them too.
    """
    outside = set(funcs) - set(func_actions) - excluded - TRANSITION_SETTERS
    outside -= _SETTER_INTERNALS
    reach = (recursion_set | outside) - excluded
    reached_from: Dict[str, Set[str]] = {}  # function -> its interaction roots
    entered: Set[str] = set()
    for root in outside:
        hit = reachable(root, funcs, reach)
        entered |= hit
        if root in interactions:
            for name in hit:
                reached_from.setdefault(name, set()).add(root)

    rows: Set[Tuple] = set()
    for name in entered:
        fn = funcs[name]
        for call in fn.calls:
            if not _is_transition(fn, call) or len(call.args) <= _ACTION_ARG:
                continue
            text = call.args[_ACTION_ARG]
            for target in resolver.resolve(fn, call, text):
                if target.action == _ZERO_STATE or target.function not in entered:
                    continue
                roots = reached_from.get(target.function, set())
                triggers: List[Optional[str]] = [call.case]
                if roots:
                    triggers = [*sorted(t for r in roots for t in interactions[r])]
                for trigger in triggers:
                    rows.add(
                        (
                            target.action,
                            "interaction" if roots else target.file.split("/")[-1][:-2],
                            trigger,
                            target.condition,
                            target.function,
                            call.callee,
                            text,
                            target.file,
                            target.line,
                        )
                    )
    key = lambda row: tuple(str(value) for value in row)  # noqa: E731
    return [SM64MarioActionEntry(*row) for row in sorted(rows, key=key)]


# A bitwise-AND test `arg & FLAG` (not the logical `&&`), used to spot a return
# value or a transition that is gated by a flag argument.
_BIT_AND = re.compile(r"(\w+)\s*(?<!&)&(?!&)\s*([A-Za-z_]\w*)")

# A guard on the *source action's* own flags: `m->action & ACT_FLAG_X` (the action
# must have the flag) or `!(m->action & (A | B))` (it must have none of them). When
# the guard is a necessary AND conjunct (no `||` in the condition), an action whose
# decoded flags fail it can never run the transition, so the edge is refuted -- the
# same idea as the argument-flag gate, read straight off mario_action.flags_json.
_NEG_ACTION_FLAG = re.compile(r"!\s*\(\s*m->action\s*&\s*([^)]*)\)")
_POS_ACTION_FLAG = re.compile(r"m->action\s*&\s*(\([^)]*\)|ACT_FLAG_[A-Z0-9_]+)")
_ACT_FLAG_NAME = re.compile(r"ACT_FLAG_([A-Z0-9_]+)")


def _action_flag_gate(condition: Optional[str], flags: Set[str]) -> Optional[str]:
    """Return a reason if ``condition``'s ``m->action & ACT_FLAG_*`` guard makes the
    transition impossible for an action with ``flags`` (else ``None``).

    ``m->action`` at the guard is the source action's own value, so the test is a
    static check against its decoded flags. Conservative: a ``||`` anywhere means
    the flag test may not be a necessary conjunct, so we refute nothing.
    """
    if not condition or "||" in condition:
        return None
    # `!(m->action & (A | B))` -- the action must have NONE of A, B.
    for neg in _NEG_ACTION_FLAG.finditer(condition):
        names = _ACT_FLAG_NAME.findall(neg.group(1))
        if names and (flags & set(names)):
            return "!(" + " | ".join("ACT_FLAG_" + n for n in names) + ")"
    # `m->action & (A | B)` -- the action must have AT LEAST ONE of A, B.
    for pos in _POS_ACTION_FLAG.finditer(_NEG_ACTION_FLAG.sub("", condition)):
        names = _ACT_FLAG_NAME.findall(pos.group(1))
        if names and not (flags & set(names)):
            return " | ".join("ACT_FLAG_" + n for n in names)
    return None


def _guards_gate(guards: Sequence[str], flags: Set[str]) -> Optional[str]:
    """The first of a transition's enclosing guards that ``flags`` rules out."""
    for guard in guards:
        gated_by = _action_flag_gate(guard, flags)
        if gated_by is not None:
            return gated_by
    return None


def _lines_after_change(fn_node) -> Set[int]:
    """Lines of the calls a function can make after it has changed the action.

    act_dive_slide sets ACT_STOMACH_SLIDE_STOP and carries on to
    mario_check_object_grab, so what that tests of m->action is no longer about
    the dive slide. A setter counts if it is a statement of its own with no return
    after it on its way out; a call in another branch of the same if or switch is
    not after it.
    """
    lines: Set[int] = set()
    for stmt in iter_nodes(fn_node, "expression_statement"):
        expr = stmt.named_children[0] if stmt.named_children else None
        callee = expr.child_by_field_name("function") if expr is not None else None
        if callee is None or callee.text.decode() not in TRANSITION_SETTERS:
            continue
        later: Set[int] = set()
        node = stmt
        returned = False
        while node != fn_node and not returned:
            parent = node.parent
            if parent.type in ("compound_statement", "case_statement"):
                for sibling in parent.named_children:
                    if sibling.start_byte < node.end_byte:
                        continue
                    if sibling.type == "break_statement":
                        break
                    if sibling.type == "case_statement":
                        if any(c.type == "break_statement" for c in node.children):
                            break
                    for call in iter_nodes(sibling, "call_expression"):
                        later.add(call.start_point[0] + 1)
                    if sibling.type == "return_statement":
                        returned = True
                        break
            node = parent
        lines |= later
    return lines


def _function_nodes(trees: List) -> Dict[str, Any]:
    """Map function name -> its function_definition node, across the given trees."""
    nodes: Dict[str, Any] = {}
    for tree in trees:
        for fn_node in iter_nodes(tree.root_node, "function_definition"):
            name = function_name(fn_node)
            if name is not None:
                nodes.setdefault(name, fn_node)
    return nodes


def _enclosing_param_flag(node, params: Set[str]) -> Optional[str]:
    """If ``node`` only runs under an ``if (param & FLAG)``, return ``FLAG``.

    Walks the enclosing ``if`` conditions up to the function boundary, looking for
    a bitwise-AND of one of the function's parameters with an UPPER_CASE macro --
    i.e. the run is gated by a flag the caller passed in.
    """
    cur = node.parent
    while cur is not None and cur.type != "function_definition":
        if cur.type == "if_statement":
            cond = cur.child_by_field_name("condition")
            if cond is not None:
                for a, b in _BIT_AND.findall(cond.text.decode()):
                    if a in params and b.isupper():
                        return b
                    if b in params and a.isupper():
                        return a
        cur = cur.parent
    return None


def _return_gate_map(repo: Path) -> Dict[str, str]:
    """Discover, from the code, which returned constants are gated by which flag.

    A constant is "flag-gated" only if *every* ``return CONST;`` runs under
    ``if (param & FLAG)`` for the *same* ``FLAG`` -- i.e. the result is impossible
    unless the caller passed that flag. In vanilla this finds
    ``AIR_STEP_GRABBED_CEILING -> AIR_STEP_CHECK_HANG`` and
    ``AIR_STEP_GRABBED_LEDGE -> AIR_STEP_CHECK_LEDGE_GRAB`` -- the contract behind
    the false hang/ledge edges -- without hardcoding those names. A result also
    returned ungated (like ``AIR_STEP_NONE``) is correctly *not* gated.
    """
    game_dir = repo.joinpath(*MARIO_SUBDIR)
    const_re = re.compile(r"^[A-Z][A-Z0-9_]+$")
    seen: Dict[str, Set[Optional[str]]] = {}
    for filename in (*MARIO_FILES, *MARIO_STEP_FILES):
        path = game_dir / filename
        if not path.is_file():
            continue
        tree = parse_tree(path, strip_conditionals=True)
        for fn_node in iter_nodes(tree.root_node, "function_definition"):
            params = {p for p in function_params(fn_node) if p}
            body = fn_node.child_by_field_name("body")
            if not params or body is None:
                continue
            for ret in iter_nodes(body, "return_statement"):
                val = next((c for c in ret.named_children if c.type != "comment"), None)
                if val is None or not const_re.match(val.text.decode().strip()):
                    continue
                seen.setdefault(val.text.decode().strip(), set()).add(
                    _enclosing_param_flag(ret, params)
                )
    gate: Dict[str, str] = {}
    for const, flags in seen.items():
        if len(flags) == 1 and None not in flags:
            flag = next(iter(flags))
            if flag is not None:
                gate[const] = flag
    return gate


def _refuted_edges(
    repo: Path,
    funcs: Dict[str, Func],
    func_nodes: Dict[str, Any],
    func_actions: Dict[str, Set[str]],
    action_names: Set[str],
) -> Dict[Tuple[str, str, str], str]:
    """Find literal transitions the call graph reaches but a flag never enables.

    A transition set inside ``switch (r) { case CONST: set_mario_action(ACT_X) }``
    where ``CONST`` is only returned under ``arg & FLAG`` (see ``_return_gate_map``)
    can only fire if the helper is *called with* ``FLAG``. The call graph alone
    attributes the literal to every caller; here we refute it for callers that do
    not pass ``FLAG``. Returns ``{(source_action, helper_function, ACT_X): FLAG}``
    for each refuted edge -- e.g. ``(ACT_BACKFLIP, common_air_action_step,
    ACT_START_HANGING): AIR_STEP_CHECK_HANG`` (backflip passes stepArg 0, so it
    can never grab a ceiling). A helper that passes the flag itself (a
    self-contained handler like ``act_water_jump``) satisfies it for everyone.
    """
    gate_map = _return_gate_map(repo)
    if not gate_map:
        return {}

    callers: Dict[str, List[Tuple[str, List[str]]]] = {}
    for fn in funcs.values():
        for call in fn.calls:
            callers.setdefault(call.callee, []).append((fn.name, call.args))

    refuted: Dict[Tuple[str, str, str], str] = {}
    for hname, sources in func_actions.items():
        fn_node = func_nodes.get(hname)
        body = fn_node.child_by_field_name("body") if fn_node is not None else None
        if body is None:
            continue
        body_text = body.text.decode()
        for switch in iter_nodes(body, "switch_statement"):
            sbody = switch.child_by_field_name("body")
            if sbody is None:
                continue
            for case in sbody.named_children:
                if case.type != "case_statement":
                    continue
                value = case.child_by_field_name("value")
                if value is None:
                    continue
                flag = gate_map.get(value.text.decode().strip())
                if flag is None:
                    continue
                targets = {
                    call.args[_ACTION_ARG]
                    for call in collect_calls(case)
                    if call.callee in TRANSITION_SETTERS
                    and len(call.args) > _ACTION_ARG
                    and call.args[_ACTION_ARG] in action_names
                }
                if not targets:
                    continue
                flag_re = re.compile(rf"\b{re.escape(flag)}\b")
                # The helper passes the flag itself -> reachable for all sources.
                if flag_re.search(body_text):
                    continue
                # Forwarded flag: only callers that pass it can reach the case.
                valid: Set[str] = set()
                for caller, cargs in callers.get(hname, ()):
                    if any(flag_re.search(a) for a in cargs):
                        valid |= func_actions.get(caller, set())
                for to_action in targets:
                    for src in sources:
                        if src not in valid:
                            refuted[(src, hname, to_action)] = flag
    return refuted


def parse_mario_actions(repo: Path) -> ParsedMarioActions:
    """Build the mario_action nodes and the mario_action_call edge backbone."""
    header_file = repo / "include" / "sm64.h"
    game_dir = repo.joinpath(*MARIO_SUBDIR)
    if not header_file.is_file() or not game_dir.is_dir():
        return ParsedMarioActions([], [], [], [])

    actions, group_by_value, flag_bits = _parse_action_constants(
        header_file.read_text()
    )
    action_names = {name for name, _ in actions}

    # Parse mario.c + the per-group action files into one function table and keep
    # their trees for the dispatcher-switch walk.
    funcs: Dict[str, Func] = {}
    trees = []
    outside_fns: Set[str] = set()
    for filename in (*MARIO_FILES, *HELPER_FILES, *OUTSIDE_FILES):
        path = game_dir / filename
        if not path.is_file():
            continue
        rel = path.relative_to(repo).as_posix()
        # Strip preprocessor conditionals so brace-splitting #if ENABLE_RUMBLE
        # blocks don't drop handlers like act_lava_boost / act_start_sleeping.
        tree = parse_tree(path, strip_conditionals=True)
        trees.append(tree)
        for fn in functions_from_tree(tree, rel):
            funcs[fn.name] = fn
            if filename in OUTSIDE_FILES:
                outside_fns.add(fn.name)
    func_nodes = _function_nodes(trees)
    _add_action_writes(funcs, func_nodes)

    handlers = _dispatch_handlers(trees)
    nodes = _action_nodes(actions, group_by_value, flag_bits, handlers, funcs)

    # Reachability: from each action's handler, follow the call graph through
    # Mario's action code (everything except the setter leaves), attributing every
    # reached function to that action. A helper shared by many actions is
    # attributed to all of them -- those are all real possible transitions.
    recursion_set = {
        name
        for name in funcs
        if name not in TRANSITION_SETTERS
        and name not in _SETTER_INTERNALS
        and name not in outside_fns
    }
    _add_callback_calls(funcs, recursion_set)
    func_actions: Dict[str, Set[str]] = {}
    # (action, function) pairs that can run once the handler has already moved on
    # to another action: m->action says nothing about the source there.
    moved_on: Set[Tuple[str, str]] = set()
    for action, handler in handlers.items():
        if action not in action_names or handler not in funcs:
            continue
        for reached in reachable(handler, funcs, recursion_set):
            func_actions.setdefault(reached, set()).add(action)
        late_lines = _lines_after_change(func_nodes[handler])
        for call in funcs[handler].calls:
            if call.line in late_lines and call.callee in recursion_set:
                for reached in reachable(call.callee, funcs, recursion_set):
                    moved_on.add((action, reached))

    # Group-wide cancels: each per-group dispatcher mario_execute_*_action runs
    # check_common_*_cancels (and a couple of fixed-target helpers) BEFORE its
    # switch, so those transitions apply to every action in the group rather than
    # one handler -- the handler walk above starts at handlers and never reaches
    # them, leaving ACT_DROWNING / ACT_SQUISHED / ACT_VERTICAL_WIND with no
    # incoming edge. Walk from each dispatcher with the handlers treated as leaves
    # (so only the ambient pre/post-switch code is reached) and attribute it to
    # the whole group.
    handler_fns = set(handlers.values())
    ambient_set = recursion_set - handler_fns
    dispatchers = _dispatcher_groups(trees)
    for dispatcher, labels in dispatchers.items():
        if dispatcher not in funcs:
            continue
        group = {a for a in labels if a in action_names}
        if not group:
            continue
        for reached in reachable(dispatcher, funcs, ambient_set):
            func_actions.setdefault(reached, set()).update(group)

    # Refute call-graph edges a flag argument disproves: a literal transition
    # inside a flag-gated switch case (e.g. set_mario_action(ACT_START_HANGING)
    # under case AIR_STEP_GRABBED_CEILING) is only real for callers that pass the
    # gating flag (AIR_STEP_CHECK_HANG). The rest are tagged on the backbone and
    # dropped from mario_transition; see _refuted_edges.
    refuted = _refuted_edges(repo, funcs, func_nodes, func_actions, action_names)

    # Each action's own flags, to refute edges guarded by m->action & ACT_FLAG_*:
    # a group-wide cancel like check_for_instant_quicksand only fires for
    # invulnerable actions (m->action & ACT_FLAG_INVULNERABLE), so attributing it
    # to the whole cutscene group over-connects ACT_QUICKSAND_DEATH. See
    # _action_flag_gate.
    action_flags = {n.action_name: set(json.loads(n.flags_json)) for n in nodes}

    # Emit one row per (action, transition site), stably ordered, and collect the
    # literal-at-site edges (the resolved ones below only add transitions the
    # literal mario_transition view cannot already see).
    resolver = TargetResolver(funcs, trees, action_names)
    calls: List[SM64MarioActionCall] = []
    literal_edges: Set[Tuple[str, str]] = set()
    computed: List[Tuple[str, str, Any]] = []  # (action, source, Target)
    for name in sorted(func_actions):
        fn = funcs[name]
        for seq, call in enumerate(fn.calls):
            if not _is_transition(fn, call):
                continue
            target = call.args[_ACTION_ARG] if len(call.args) > _ACTION_ARG else None
            targets = []
            if target is not None and target not in action_names:
                if call.callee in fn.params:
                    targets = resolver.resolve_callback(
                        fn, call, target, set(TRANSITION_SETTERS)
                    )
                else:
                    targets = resolver.resolve(fn, call, target)
                source = "expr" if "?" in target else target
                for resolved in targets:
                    for action in sorted(func_actions.get(resolved.function, ())):
                        computed.append((action, source, resolved))
            for action in sorted(func_actions[name]):
                gated_by = (
                    refuted.get((action, name, target)) if target is not None else None
                )
                if (
                    gated_by is None
                    and target in action_names
                    and (action, name) not in moved_on
                ):
                    gated_by = _guards_gate(call.guards, action_flags[action])
                if target in action_names and gated_by is None:
                    literal_edges.add((action, target or ""))
                calls.append(
                    SM64MarioActionCall(
                        action_name=action,
                        function=name,
                        seq=seq,
                        call=call.callee,
                        target=target,
                        condition=call.condition,
                        args=", ".join(call.args),
                        args_json=json.dumps(call.args),
                        file=fn.file,
                        line=call.line,
                        gated_by=gated_by,
                        resolved=target in action_names or bool(targets),
                    )
                )

    # One row per edge; a way that its guards refute only counts if there is no
    # other (and never if the edge is already refuted as a literal).
    data: Dict[Tuple[str, str], SM64MarioActionDataTransition] = {}
    for action, source, resolved in computed:
        edge = (action, resolved.action)
        if resolved.action == _ZERO_STATE or edge in literal_edges:
            continue
        gated_by = (
            None
            if (action, resolved.function) in moved_on
            else _guards_gate(resolved.guards, action_flags[action])
        )
        if edge in data and (gated_by is not None or data[edge].gated_by is None):
            continue
        data[edge] = SM64MarioActionDataTransition(
            action,
            resolved.action,
            source,
            resolved.condition,
            resolved.function,
            resolved.file,
            resolved.line,
            gated_by,
        )
    for row in _setter_remaps(func_nodes, funcs, handlers, action_names):
        data.setdefault((row.action_name, row.to_action), row)

    entries = _entries(
        funcs,
        func_actions,
        recursion_set,
        set(dispatchers) | handler_fns,
        _interaction_handlers(trees),
        resolver,
    )
    return ParsedMarioActions(
        nodes,
        sorted(calls, key=_call_order),
        [data[edge] for edge in sorted(data)],
        entries,
    )


def _call_order(row: SM64MarioActionCall) -> Tuple[str, str, int]:
    return (row.function, row.action_name, row.seq)
