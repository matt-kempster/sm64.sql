"""Unit tests for the native-C behavior-call parser (tree-sitter based).

These build a tiny fake decomp tree on disk so the reachability attribution can
be exercised without a full checkout.
"""

from pathlib import Path
from typing import Dict, List

from sm64_sql.behavior_call import parse_behavior_calls, parse_c_functions


def _behaviors_dir(tmp_path: Path) -> Path:
    d = tmp_path / "src" / "game" / "behaviors"
    d.mkdir(parents=True)
    return d


def test_parse_c_functions_finds_defs_and_calls(tmp_path: Path):
    src = tmp_path / "f.c"
    src.write_text(
        "void *make_thing(s32 n) {\n"  # pointer-returning function
        "    return spawn_object(o, MODEL_STAR, bhvStar);\n"
        "}\n"
        "void plain(void) {\n"
        "    s32 x = (s32)(o->oForwardVel);\n"  # cast shaped like a call
        "}\n"
    )
    funcs = {f.name: f for f in parse_c_functions(src, "f.c")}
    assert set(funcs) == {"make_thing", "plain"}
    # The cast "(s32)(...)" is not recorded as a call; only the real spawn is.
    assert [c.callee for c in funcs["make_thing"].calls] == ["spawn_object"]
    assert funcs["make_thing"].calls[0].args == ["o", "MODEL_STAR", "bhvStar"]
    assert [c.callee for c in funcs["plain"].calls] == []


def test_multiline_call_is_captured(tmp_path: Path):
    src = tmp_path / "f.c"
    src.write_text(
        "void loop(void) {\n"
        "    spawn_object_relative(\n"
        "        0, 0, 0,\n"
        "        o, MODEL_STAR,\n"
        "        bhvStar);\n"
        "}\n"
    )
    (fn,) = parse_c_functions(src, "f.c")
    (call,) = fn.calls
    assert call.callee == "spawn_object_relative"
    # tree-sitter splits the argument list structurally, across lines.
    assert call.args[-2:] == ["MODEL_STAR", "bhvStar"]


def test_reachability_attributes_helpers_to_behavior(tmp_path: Path):
    _behaviors_dir(tmp_path).joinpath("thing.inc.c").write_text(
        "void thing_helper(void) {\n"
        "    spawn_object(o, MODEL_SMOKE, bhvSmoke);\n"
        "}\n"
        "void bhv_thing_loop(void) {\n"
        "    cur_obj_play_sound_2(SOUND_GENERAL_COIN);\n"
        "    thing_helper();\n"
        "}\n"
    )
    roots: Dict[str, List[str]] = {"bhv_thing_loop": ["bhvThing"]}
    rows = parse_behavior_calls(tmp_path, roots).calls

    # Every call is attributed to bhvThing, including the spawn made two levels
    # deep inside the helper the loop calls.
    assert {r.behavior_name for r in rows} == {"bhvThing"}
    spawns = [r for r in rows if r.call == "spawn_object"]
    assert len(spawns) == 1
    assert spawns[0].function == "thing_helper"
    assert spawns[0].file == "src/game/behaviors/thing.inc.c"
    assert {r.call for r in rows} == {
        "cur_obj_play_sound_2",
        "thing_helper",
        "spawn_object",
    }


def test_shared_helper_attributed_to_every_caller(tmp_path: Path):
    _behaviors_dir(tmp_path).joinpath("shared.inc.c").write_text(
        "void make_respawner(void) {\n"
        "    spawn_object(o, MODEL_NONE, bhvRespawner);\n"
        "}\n"
        "void bhv_a_loop(void) { make_respawner(); }\n"
        "void bhv_b_loop(void) { make_respawner(); }\n"
    )
    roots = {"bhv_a_loop": ["bhvA"], "bhv_b_loop": ["bhvB"]}
    rows = parse_behavior_calls(tmp_path, roots).calls
    # The shared helper's spawn is attributed to both behaviors that reach it.
    respawner = {r.behavior_name for r in rows if r.call == "spawn_object"}
    assert respawner == {"bhvA", "bhvB"}


def test_external_root_outside_behaviors_dir(tmp_path: Path):
    # A behaviors/ file exists (so the dir is present) but the root lives in a
    # menu file, like the real act-selector / menu-button behaviors.
    _behaviors_dir(tmp_path).joinpath("placeholder.inc.c").write_text(
        "void bhv_placeholder(void) {}\n"
    )
    menu = tmp_path / "src" / "menu"
    menu.mkdir(parents=True)
    menu.joinpath("star_select.c").write_text(
        "void bhv_act_selector_loop(void) {\n"
        "    cur_obj_play_sound_2(SOUND_MENU_CLICK);\n"
        "}\n"
    )
    roots = {"bhv_act_selector_loop": ["bhvActSelector"]}
    rows = parse_behavior_calls(tmp_path, roots).calls
    # The external root's direct call is captured and attributed.
    assert any(
        r.behavior_name == "bhvActSelector"
        and r.call == "cur_obj_play_sound_2"
        and r.file == "src/menu/star_select.c"
        for r in rows
    )


def test_external_root_recurses_into_its_static_helpers(tmp_path: Path):
    # Like Toad: the loop lives in mario_misc.c and the star is spawned by a
    # file-local helper. A shared (non-static) function in that file stays a leaf.
    _behaviors_dir(tmp_path).joinpath("spawn.inc.c").write_text(
        "void bhv_spawn_star(s32 i) {\n"
        "    spawn_object(o, MODEL_STAR, bhvStar);\n"
        "}\n"
    )
    tmp_path.joinpath("src", "game", "mario_misc.c").write_text(
        "static void toad_talking(void) { bhv_spawn_star(0); }\n"
        "void shared(void) { spawn_object(o, MODEL_SMOKE, bhvSmoke); }\n"
        "void bhv_toad_loop(void) { toad_talking(); shared(); }\n"
    )
    rows = parse_behavior_calls(tmp_path, {"bhv_toad_loop": ["bhvToad"]}).calls
    spawned = {a for r in rows if r.call == "spawn_object" for a in r.args.split(", ")}
    assert "bhvStar" in spawned
    assert "bhvSmoke" not in spawned


def test_action_function_table_is_followed(tmp_path: Path):
    # The common SM64 idiom: a loop dispatches per-frame logic through a
    # function-pointer table via cur_obj_call_action_function. Reachability must
    # follow that into each action function (and the spawns/sounds inside them),
    # which a plain call graph cannot see.
    _behaviors_dir(tmp_path).joinpath("boss.inc.c").write_text(
        "void boss_act_attack(void) {\n"
        "    spawn_object(o, MODEL_FIRE, bhvFlame);\n"
        "}\n"
        "void boss_act_idle(void) {\n"
        "    cur_obj_play_sound_2(SOUND_OBJ_BOSS);\n"
        "}\n"
        "void (*sBossActions[])(void) = { NULL, boss_act_idle, boss_act_attack };\n"
        "void bhv_boss_loop(void) {\n"
        "    cur_obj_call_action_function(sBossActions);\n"
        "}\n"
    )
    rows = parse_behavior_calls(tmp_path, {"bhv_boss_loop": ["bhvBoss"]}).calls
    reached = {r.function for r in rows}
    # Both action functions are reached even though nothing calls them directly.
    assert {"boss_act_attack", "boss_act_idle"} <= reached
    spawns = [r for r in rows if r.call == "spawn_object"]
    assert len(spawns) == 1
    assert spawns[0].args == "o, MODEL_FIRE, bhvFlame"
    assert spawns[0].behavior_name == "bhvBoss"


def test_data_table_and_forwarded_spawns_are_resolved(tmp_path: Path):
    # Two runtime-target spawns the literal-only view cannot see:
    #  - a wrapper forwards a literal behavior parameter (case C)
    #  - a helper spawns from a static {model, behavior} table passed in (case B)
    _behaviors_dir(tmp_path).joinpath("box.inc.c").write_text(
        "struct Contents { u8 bp; s16 model; const BehaviorScript *behavior; };\n"
        "struct Contents sBoxContents[] = {\n"
        "    { 0, MODEL_STAR, bhvSpawnedStar },\n"
        "    { 1, MODEL_1UP, bhv1UpWalking },\n"
        "};\n"
        "void spawn_one(s16 model, const BehaviorScript *behavior) {\n"
        "    spawn_object(o, model, behavior);\n"
        "}\n"
        "void box_spawn_contents(struct Contents *contents) {\n"
        "    spawn_object(o, contents->model, contents->behavior);\n"
        "}\n"
        "void bhv_box_loop(void) {\n"
        "    spawn_one(MODEL_COIN, bhvCoin);\n"
        "    box_spawn_contents(sBoxContents);\n"
        "}\n"
    )
    spawns = parse_behavior_calls(tmp_path, {"bhv_box_loop": ["bhvBox"]}).data_spawns
    edges = {(s.behavior_name, s.spawned_behavior) for s in spawns}
    assert ("bhvBox", "bhvCoin") in edges  # forwarded literal (case C)
    assert ("bhvBox", "bhvSpawnedStar") in edges  # from the table (case B)
    assert ("bhvBox", "bhv1UpWalking") in edges  # from the table (case B)
    # The model paired in the same table row comes through.
    star = next(s for s in spawns if s.spawned_behavior == "bhvSpawnedStar")
    assert star.spawned_model == "MODEL_STAR"


def test_unparsed_root_is_skipped(tmp_path: Path):
    # A CALL_NATIVE root with no definition anywhere (e.g. a macro template, or
    # an engine helper used directly as a loop) simply contributes no rows.
    _behaviors_dir(tmp_path).joinpath("thing.inc.c").write_text(
        "void bhv_thing_loop(void) { cur_obj_play_sound_2(SOUND_GENERAL_COIN); }\n"
    )
    roots = {"bhv_thing_loop": ["bhvThing"], "func": ["bhvBogus"]}
    rows = parse_behavior_calls(tmp_path, roots).calls
    assert {r.behavior_name for r in rows} == {"bhvThing"}


def test_variant_byte_refutes_the_siblings_branch(tmp_path: Path):
    # The bullies share a loop; only the big one's death spawns the star.
    _behaviors_dir(tmp_path).joinpath("bully.inc.c").write_text(
        "void bhv_small_init(void) { o->oBhvParams2ndByte = BP_SMALL; }\n"
        "void bhv_big_init(void) { o->oBhvParams2ndByte = BP_BIG; }\n"
        "void bhv_maybe_init(void) {\n"
        "    if (o->oTimer == 0) { o->oBhvParams2ndByte = BP_SMALL; }\n"
        "}\n"
        "void spawn_star(void) { spawn_object(o, MODEL_STAR, bhvStar); }\n"
        "void bhv_loop(void) {\n"
        "    if (o->oBhvParams2ndByte == BP_SMALL) {\n"
        "        if (o->oTimer == 1) { spawn_object(o, MODEL_COIN, bhvCoin); }\n"
        "    } else {\n"
        "        spawn_star();\n"
        "    }\n"
        "    if (o->oTimer == 2 || o->oBhvParams2ndByte == BP_BIG) {\n"
        "        spawn_object(o, MODEL_SMOKE, bhvSmoke);\n"
        "    }\n"
        "}\n"
    )
    roots = {
        "bhv_small_init": ["bhvSmall"],
        "bhv_big_init": ["bhvBig"],
        "bhv_maybe_init": ["bhvMaybe"],
        "bhv_loop": ["bhvSmall", "bhvBig", "bhvMaybe", "bhvPlaced", "bhvScripted"],
    }
    rows = parse_behavior_calls(
        tmp_path,
        roots,
        {"bhvScripted": ["BP_BIG"]},
        {"BP_SMALL": 0, "BP_BIG": 1},
    ).calls

    def spawns(behavior):
        return {
            r.args.split(", ")[-1]
            for r in rows
            if r.behavior_name == behavior
            and r.call == "spawn_object"
            and r.gated_by is None
        }

    # A guard with || is never trusted, so everyone keeps the smoke.
    assert spawns("bhvSmall") == {"bhvCoin", "bhvSmoke"}
    assert spawns("bhvBig") == {"bhvStar", "bhvSmoke"}
    assert spawns("bhvScripted") == {"bhvStar", "bhvSmoke"}
    # Unknown (set by placement) or only sometimes set: keep both branches.
    assert spawns("bhvMaybe") == {"bhvCoin", "bhvStar", "bhvSmoke"}
    assert spawns("bhvPlaced") == {"bhvCoin", "bhvStar", "bhvSmoke"}
    # The refuted call stays, with the guard that rules it out.
    refuted = [r for r in rows if r.behavior_name == "bhvSmall" and r.gated_by]
    assert [(r.call, r.gated_by) for r in refuted] == [
        ("spawn_star", "!(o->oBhvParams2ndByte == BP_SMALL)")
    ]
