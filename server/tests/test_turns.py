# ABOUTME: Per-turn usage: each model call becomes one turn, merged per Claude message id, and
# ABOUTME: api_calls counts those turns, since Claude's result reports 1 for a whole multi-call run.
import json

from swarm.adapters.base import RunUsage, TurnUsage
from swarm.adapters.claude import ClaudeAdapter
from swarm.adapters.opencode import OpenCodeAdapter
from swarm.adapters.pi import PiAdapter
from swarm.runner import _record_turn, _run_usage_with_turns


def assistant_line(message_id: str, block: dict, output_tokens: int, thinking: int = 0) -> str:
    usage = {
        "input_tokens": 3,
        "cache_read_input_tokens": 100,
        "cache_creation_input_tokens": 7,
        "output_tokens": output_tokens,
        "output_tokens_details": {"thinking_tokens": thinking},
    }
    message = {"id": message_id, "content": [block], "usage": usage}
    return json.dumps({"type": "assistant", "message": message})


def test_claude_lines_of_one_message_share_a_turn_and_keep_the_largest_count():
    turns: dict[str, TurnUsage] = {}
    adapter = ClaudeAdapter()
    thinking = {"type": "thinking", "thinking": "hmm"}
    text = {"type": "text", "text": "done"}
    for line in (
        assistant_line("msg_a", thinking, output_tokens=4, thinking=2),
        assistant_line("msg_a", text, output_tokens=9, thinking=2),
    ):
        for event in adapter.parse_line(line, "anthropic"):
            if event.kind == "turn":
                _record_turn(turns, event.turn)

    assert list(turns) == ["msg_a"]
    turn = turns["msg_a"]
    assert (turn.output_tokens, turn.reasoning_tokens) == (9, 2)
    assert (turn.input_tokens, turn.cache_read_tokens, turn.cache_write_tokens) == (3, 100, 7)
    assert turn.context_tokens() == 110


def test_claude_turn_events_are_not_published_and_text_is_kept():
    events = ClaudeAdapter().parse_line(
        assistant_line("msg_b", {"type": "text", "text": "hi"}, output_tokens=2), "anthropic"
    )
    assert [event.kind for event in events] == ["text", "turn"]


def test_claude_assistant_without_usage_makes_no_turn():
    line = json.dumps({"type": "assistant", "message": {"id": "msg_c", "content": []}})
    assert ClaudeAdapter().parse_line(line, "anthropic") == []


def test_lines_without_a_message_id_each_count_as_a_call():
    turns: dict[str, TurnUsage] = {}
    for _ in range(3):
        _record_turn(turns, TurnUsage(output_tokens=5))
    assert len(turns) == 3


def test_turns_override_the_harness_call_count():
    usage = RunUsage(source="claude.result", input_tokens=4, api_calls=1)
    turns = [TurnUsage(message_id="a", input_tokens=2), TurnUsage(message_id="b", input_tokens=2)]
    merged = _run_usage_with_turns(usage, turns, "claude")
    assert merged.api_calls == 2
    assert merged.source == "claude.result"
    assert merged.input_tokens == 4


def test_turns_without_a_result_are_summed_so_a_killed_run_keeps_its_tokens():
    turns = [
        TurnUsage(message_id="a", input_tokens=10, cache_read_tokens=50, output_tokens=3),
        TurnUsage(message_id="b", input_tokens=1, cache_read_tokens=60, reasoning_tokens=4),
    ]
    usage = _run_usage_with_turns(None, turns, "claude")
    assert usage is not None
    assert (usage.source, usage.api_calls) == ("claude.turns", 2)
    assert (usage.input_tokens, usage.cache_read_tokens) == (11, 110)
    assert (usage.output_tokens, usage.reasoning_tokens) == (3, 4)


def test_no_turns_leaves_usage_alone():
    usage = RunUsage(source="hermes.file", api_calls=0)
    assert _run_usage_with_turns(usage, [], "hermes") is usage
    assert _run_usage_with_turns(None, [], "hermes") is None


def test_opencode_step_and_pi_message_each_record_one_turn():
    step = {"type": "step_finish", "part": {"tokens": {"input": 5, "output": 2, "reasoning": 1}}}
    events = OpenCodeAdapter().parse_line(json.dumps(step), "a")
    turns = [event.turn for event in events if event.kind == "turn"]
    assert [(turn.input_tokens, turn.output_tokens, turn.reasoning_tokens) for turn in turns] == [
        (5, 2, 1)
    ]

    message = {"role": "assistant", "content": [], "usage": {"input": 9, "output": 4}}
    line = json.dumps({"type": "message_end", "message": message})
    pi_turns = [e.turn for e in PiAdapter().parse_line(line, "a") if e.kind == "turn"]
    assert [(turn.input_tokens, turn.output_tokens) for turn in pi_turns] == [(9, 4)]
