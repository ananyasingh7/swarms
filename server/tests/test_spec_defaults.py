# ABOUTME: Pins the chief cadence defaults: fresh sessions every 3 turns, 20-minute heartbeat,
# ABOUTME: 120-minute idle heartbeat, 15-minute routine batching. Pure schema test, no Postgres needed.
from swarm.spec import ChiefSpec


def test_chief_cadence_defaults_favor_fewer_tokens():
    chief = ChiefSpec(harness="fake")
    assert chief.max_session_turns == 3
    assert chief.heartbeat_minutes == 20
    assert chief.idle_heartbeat_minutes == 120
    assert chief.routine_wake_minutes == 15
