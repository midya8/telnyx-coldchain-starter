from coldchain.outbox import Outbox


def reading(t=4.5):
    return {"ts": 1764700000000, "temp_c": t, "rsrp_dbm": -97}


def test_seq_is_assigned_at_capture_and_survives_a_restart(tmp_path):
    path = str(tmp_path / "o.sqlite3")
    ob = Outbox(path)
    epoch = ob.seq_epoch
    assert [ob.capture(reading())["seq"] for _ in range(3)] == [0, 1, 2]
    ob.ack([0, 1, 2])
    ob.close()

    ob2 = Outbox(path)  # reboot
    assert ob2.seq_epoch == epoch
    assert ob2.capture(reading())["seq"] == 3


def test_a_wiped_store_gets_a_new_epoch(tmp_path):
    a = Outbox(str(tmp_path / "a.sqlite3")).seq_epoch
    b = Outbox(str(tmp_path / "b.sqlite3")).seq_epoch
    assert a != b and 1 <= a < 2**32 and 1 <= b < 2**32


def test_peek_is_ordered_and_ack_removes(tmp_path):
    ob = Outbox(str(tmp_path / "o.sqlite3"))
    for i in range(5):
        ob.capture(reading(4 + i))
    assert [r["seq"] for r in ob.peek(3)] == [0, 1, 2]
    assert ob.ack([0, 1]) == 2
    assert [r["seq"] for r in ob.peek(10)] == [2, 3, 4]
    assert ob.depth() == 3


def test_queue_is_bounded_and_counts_what_it_dropped(tmp_path):
    ob = Outbox(str(tmp_path / "o.sqlite3"), max_rows=3)
    for _ in range(5):
        ob.capture(reading())
    assert [r["seq"] for r in ob.peek(10)] == [2, 3, 4]
    assert ob.dropped == 2


def test_dead_letter_unblocks_the_queue(tmp_path):
    ob = Outbox(str(tmp_path / "o.sqlite3"))
    for _ in range(3):
        ob.capture(reading())
    ob.dead_letter(ob.peek(2), "server said 400")
    assert [r["seq"] for r in ob.peek(10)] == [2]
    assert ob.dead_letter_count() == 2


def test_meta_round_trips(tmp_path):
    ob = Outbox(str(tmp_path / "o.sqlite3"))
    ob.set_meta("interval_s", "10")
    assert ob.get_meta("interval_s") == "10"
    assert ob.get_meta("missing", "x") == "x"
