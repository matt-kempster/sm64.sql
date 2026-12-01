"""Parse each behavior script in ``data/behavior_data.c`` into its commands.

A behavior is a little bytecode program written as an array of command macros::

    const BehaviorScript bhvGoomba[] = {
        BEGIN(OBJ_LIST_PUSHABLE),
        OR_INT(oFlags, (OBJ_FLAG_COMPUTE_ANGLE_TO_MARIO | ...)),
        LOAD_ANIMATIONS(oAnimations, goomba_seg8_anims_0801DA4C),
        CALL_NATIVE(bhv_goomba_init),
        BEGIN_LOOP(),
            CALL_NATIVE(bhv_goomba_update),
        END_LOOP(),
    };

This records one row per command, in order (``seq``), keeping both the
comma-joined argument text (readable) and a JSON array of the top-level-split
arguments. The arguments are split here, once, with the bracket-aware splitter
so that expressions like ``(OBJ_FLAG_A | OBJ_FLAG_B)`` stay a single argument.

The high-value relations between behaviors — what each spawns, the native C
functions it calls, the animations/collision it loads — are derived from this
backbone as SQL *views* (see ``ENTITY_VIEWS`` in ``everything.py``) which read
the JSON with ``json_extract``. The raw ``args_json`` column is also what makes
a "this symbol appears in any argument position" query possible via
``json_each`` — the door left open for ad-hoc questions the views do not cover.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from sm64_sql.parse_utils import extract_call

_DEFINITION = re.compile(r"const BehaviorScript (bhv\w+)\[\]")


@dataclass
class SM64BehaviorCommand:
    behavior_name: str  # the bhv* script this command belongs to (joins behavior)
    seq: int  # 0-based position within the script; preserves command order
    command: str  # the opcode macro, e.g. CALL_NATIVE, SPAWN_CHILD, BEGIN_LOOP
    args: str  # the arguments, comment-stripped and comma-joined ("" for none)
    args_json: str  # JSON array of the top-level-split arguments ("[]" for none)


@dataclass
class SM64BehaviorJump:
    """A GOTO / CALL from one script into another (or itself).

    Many behaviors are a few commands of their own followed by a GOTO into a
    sibling's script: bhvWhompKingBoss sets two fields, then runs bhvSmallWhomp
    from its third command on. Without the jump such a behavior appears to run no
    native code at all."""

    behavior_name: str  # the script the jump is in (joins behavior)
    seq: int  # the jump's position in that script
    kind: str  # "goto" or "call"
    target_behavior: str  # the script it lands in (joins behavior)
    target_seq: int  # the command it lands on


# "#define SET_INT(field, value) \\ BC_BB(...), \\ BC_W(...)": each BC_* is a word.
_MACRO_DEF = re.compile(r"^#define\s+(\w+)\([^)]*\)\s*\\\n((?:.*\\\n)*.*)", re.M)
_BC_WORD = re.compile(r"\bBC_\w+\(")
_JUMP_TARGET = re.compile(r"(bhv\w+)((?:\s*\+\s*\d+)*)")


def parse_behavior_jumps(
    behavior_data_c: Path, commands: List[SM64BehaviorCommand]
) -> List[SM64BehaviorJump]:
    """Resolve every GOTO/CALL target to the command it lands on.

    A target is written as a word offset (``bhvSmallWhomp + 1 + 1``); the words
    each command macro emits are read from its own ``#define``.
    """
    words = {
        name: len(_BC_WORD.findall(body))
        for name, body in _MACRO_DEF.findall(behavior_data_c.read_text())
    }
    scripts: Dict[str, List[SM64BehaviorCommand]] = {}
    for command in commands:
        scripts.setdefault(command.behavior_name, []).append(command)

    jumps: List[SM64BehaviorJump] = []
    for command in commands:
        if command.command not in ("GOTO", "CALL"):
            continue
        match = _JUMP_TARGET.fullmatch(command.args)
        if match is None or match.group(1) not in scripts:
            continue
        offset = sum(int(n) for n in re.findall(r"\d+", match.group(2)))
        for target in scripts[match.group(1)]:
            if offset <= 0:
                break
            offset -= words.get(target.command, 0)
        else:
            continue  # past the end of the script: leave it unresolved
        if offset != 0:
            continue  # lands inside a command: leave it unresolved
        jumps.append(
            SM64BehaviorJump(
                command.behavior_name,
                command.seq,
                command.command.lower(),
                match.group(1),
                target.seq,
            )
        )
    return jumps


def effective_commands(
    commands: List[SM64BehaviorCommand], jumps: List[SM64BehaviorJump]
) -> Dict[str, List[SM64BehaviorCommand]]:
    """Every command each behavior runs: its own script plus what it jumps into.

    The same closure as the behavior_effective_command view.
    """
    scripts: Dict[str, List[SM64BehaviorCommand]] = {}
    for command in commands:
        scripts.setdefault(command.behavior_name, []).append(command)
    jumps_from: Dict[str, List[SM64BehaviorJump]] = {}
    for jump in jumps:
        jumps_from.setdefault(jump.behavior_name, []).append(jump)

    result: Dict[str, List[SM64BehaviorCommand]] = {}
    for behavior in scripts:
        seen: Set[Tuple[str, int]] = set()
        stack = [(behavior, 0)]
        out: Dict[Tuple[str, int], SM64BehaviorCommand] = {}
        while stack:
            script, start = stack.pop()
            if (script, start) in seen:
                continue
            seen.add((script, start))
            for command in scripts[script]:
                if command.seq >= start:
                    out.setdefault((script, command.seq), command)
            for jump in jumps_from.get(script, ()):
                if jump.seq >= start:
                    stack.append((jump.target_behavior, jump.target_seq))
        result[behavior] = list(out.values())
    return result


def parse_behavior_commands(behavior_data_c: Path) -> List[SM64BehaviorCommand]:
    """Read every ``bhv*[]`` script body into an ordered list of commands."""
    commands: List[SM64BehaviorCommand] = []
    current: Optional[str] = None
    seq = 0
    for raw in behavior_data_c.read_text().splitlines():
        line = raw.strip()
        if current is None:
            match = _DEFINITION.search(line)
            if match:
                current = match.group(1)
                seq = 0
            continue
        if line.startswith("};"):
            current = None
            continue
        call = extract_call(line)
        if call is None:
            continue
        name, parsed_args = call
        commands.append(
            SM64BehaviorCommand(
                behavior_name=current,
                seq=seq,
                command=name,
                args=", ".join(parsed_args),
                args_json=json.dumps(parsed_args),
            )
        )
        seq += 1
    return commands
