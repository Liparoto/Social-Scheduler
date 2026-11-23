"""Auto-fill must fill AROUND sends the owner scheduled by hand, not stop at them.

The bug this guards: one Reel a week, hand-scheduled ten weeks ahead, made the lane
read "queue full" (ten future sends >= min depth) and place its next posts after the
LAST of them — so the daily feed went silent for ten weeks. A hand-scheduled send now
only covers its own day, and only sends inside the lane's own horizon (its next
`target_queue_depth` slots) count towards queue depth.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as _tz
from itertools import islice

from worker.autofill import run_autofill
from worker.tests.test_autofill_lanes import make_channel, make_lane, make_post

# America/New_York in June is UTC-4, so the 18:00 slot is 22:00 UTC.
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=_tz.utc)  # Monday 08:00 local


def slot(day: int, hour_utc: int = 22) -> str:
    return (datetime(2026, 6, 1, hour_utc, 0, tzinfo=_tz.utc) + timedelta(days=day - 1)).isoformat()


def hand_scheduled(conn, channel_id, when):
    """A send the owner made in the dashboard (created_by 'bulk'), not by auto-fill."""
    pid = make_post(conn, targets=[(channel_id, "feed")], post_type="video", media_kind="video")
    conn.execute(
        """INSERT INTO publications (post_id, channel_id, scheduled_at, status, surface,
                                     created_by)
           VALUES (?,?,?, 'scheduled', 'feed', 'bulk')""",
        (pid, channel_id, when),
    )
    conn.commit()
    return pid


def autofill_days(conn, channel_id):
    rows = conn.execute(
        """SELECT scheduled_at FROM publications
            WHERE channel_id = ? AND created_by = 'autofill' ORDER BY scheduled_at""",
        (channel_id,),
    ).fetchall()
    return [datetime.fromisoformat(r["scheduled_at"]).day for r in rows]


def library(conn, channel_id, n=20):
    for i in range(n):
        make_post(conn, targets=[(channel_id, "feed")], caption=f"photo {i}")


def test_far_future_hand_scheduled_sends_do_not_stall_the_daily_queue(conn, config):
    """Ten weekly Reels scheduled weeks ahead must not stop tomorrow's daily post."""
    cid = make_channel(conn)
    make_lane(conn, channel_id=cid, min_depth=2, target=5)
    library(conn, cid)
    for week in range(10):
        hand_scheduled(conn, cid, slot(7 + 7 * week))  # Sundays: Jun 7, 14, 21, ...

    run_autofill(conn, config, NOW)

    assert autofill_days(conn, cid) == [1, 2, 3, 4, 5]


def test_a_day_with_a_hand_scheduled_send_gets_no_autofill_post(conn, config):
    """The Reel replaces that day's post rather than going out beside it."""
    cid = make_channel(conn)
    make_lane(conn, channel_id=cid, min_depth=2, target=5)
    library(conn, cid)
    hand_scheduled(conn, cid, slot(3))

    run_autofill(conn, config, NOW)

    assert autofill_days(conn, cid) == [1, 2, 4, 5]


def test_a_hand_scheduled_send_at_another_time_still_covers_its_day(conn, config):
    """Covering is by DAY: a 15:00 Reel still takes the place of that day's 18:00 post."""
    cid = make_channel(conn)
    make_lane(conn, channel_id=cid, min_depth=2, target=5)
    library(conn, cid)
    hand_scheduled(conn, cid, slot(2, hour_utc=19))

    run_autofill(conn, config, NOW)

    assert autofill_days(conn, cid) == [1, 3, 4, 5]


def test_a_full_queue_of_its_own_posts_is_still_left_alone(conn, config):
    """Regression: the normal case is unchanged — a healthy queue gets nothing added."""
    cid = make_channel(conn)
    make_lane(conn, channel_id=cid, min_depth=2, target=5)
    library(conn, cid)
    run_autofill(conn, config, NOW)
    assert autofill_days(conn, cid) == [1, 2, 3, 4, 5]

    assert run_autofill(conn, config, NOW) == 0


def test_topping_up_continues_after_its_own_last_post(conn, config):
    """Regression: once the queue runs low, new posts go after auto-fill's own last one —
    not into a gap behind it, and not after a far-future hand-scheduled send."""
    cid = make_channel(conn)
    make_lane(conn, channel_id=cid, min_depth=2, target=5)
    library(conn, cid)
    hand_scheduled(conn, cid, slot(30))
    run_autofill(conn, config, NOW)  # Jun 1-5

    later = NOW + timedelta(days=4)  # Jun 5 08:00 local: only Jun 5 is still ahead
    run_autofill(conn, config, later)

    assert autofill_days(conn, cid) == [1, 2, 3, 4, 5, 6, 7, 8, 9]


def test_two_slots_a_day_lose_only_the_slot_a_hand_send_occupies(conn, config):
    """With 09:00 and 18:00 slots, an 18:00 Reel takes the 18:00 slot; 09:00 still posts."""
    cid = make_channel(conn)
    make_lane(
        conn, channel_id=cid, min_depth=2, target=4,
        cadence='{"mode":"times","slots":[{"time":"09:00","days":["mon","tue","wed","thu",'
                '"fri","sat","sun"]},{"time":"18:00","days":["mon","tue","wed","thu","fri",'
                '"sat","sun"]}]}',
    )
    library(conn, cid)
    hand_scheduled(conn, cid, slot(2))  # Jun 2 18:00

    run_autofill(conn, config, NOW)

    rows = conn.execute(
        "SELECT scheduled_at FROM publications WHERE channel_id = ? AND created_by = 'autofill'"
        " ORDER BY scheduled_at", (cid,),
    ).fetchall()
    placed = [r["scheduled_at"] for r in rows]
    assert slot(2) not in placed, "never two posts at one instant"
    assert slot(2, hour_utc=13) in placed, "Jun 2 09:00 still gets its post"


def test_a_hand_send_on_one_group_member_covers_the_day_for_the_group(conn, config):
    """Group lane: a Reel on Instagram alone still covers that day for the whole group."""
    from worker.tests.test_autofill_lanes import make_group

    gid = make_group(conn)
    ig = make_channel(conn, name="IG", group_id=gid)
    fb = make_channel(conn, platform="facebook", name="FB", group_id=gid)
    make_lane(conn, group_id=gid, min_depth=2, target=5)
    for i in range(20):
        make_post(conn, targets=[(ig, "feed"), (fb, "feed")], caption=f"photo {i}")
    hand_scheduled(conn, ig, slot(3))

    run_autofill(conn, config, NOW)

    assert autofill_days(conn, ig) == [1, 2, 4, 5]
    assert autofill_days(conn, fb) == [1, 2, 4, 5]


INTERVAL = '{"mode":"interval","every_minutes":240,"window":{"from":"08:00","to":"20:00"},' \
           '"days":["mon","tue","wed","thu","fri","sat","sun"]}'


def test_interval_lane_is_not_blocked_by_its_own_earlier_sends(conn, config):
    """Interval mode has no fixed slot times; auto-fill's own sends must not read as
    hand-scheduled and eat the rest of their day's slots."""
    cid = make_channel(conn)
    make_lane(conn, channel_id=cid, min_depth=3, target=4, cadence=INTERVAL)
    library(conn, cid)
    run_autofill(conn, config, NOW)
    first = conn.execute(
        "SELECT COUNT(*) FROM publications WHERE channel_id=? AND created_by='autofill'", (cid,)
    ).fetchone()[0]
    assert first == 4

    # Two of the four have gone out; topping up must add exactly two more.
    sent = conn.execute(
        "SELECT id FROM publications WHERE channel_id=? ORDER BY scheduled_at LIMIT 2", (cid,)
    ).fetchall()
    conn.executemany("UPDATE publications SET status='posted' WHERE id=?",
                     [(r["id"],) for r in sent])
    conn.commit()
    assert run_autofill(conn, config, NOW) == 2

    # And no walk step was skipped: the four queued sends are consecutive steps of the
    # cadence, exactly as the very first fill would have laid them out.
    from worker.scheduling import iter_slots, parse_cadence

    queued = [datetime.fromisoformat(r["scheduled_at"]) for r in conn.execute(
        "SELECT scheduled_at FROM publications WHERE channel_id=? AND status='scheduled'"
        " ORDER BY scheduled_at", (cid,)).fetchall()]
    walk = iter_slots(parse_cadence(INTERVAL), "America/New_York", queued[0])
    steps = [queued[0]] + [dt for dt, _ in islice(walk, 3)]
    assert queued == steps


def test_interval_lane_skips_a_day_slot_for_a_hand_send(conn, config):
    """Interval mode: a hand-scheduled send takes one slot of its day, not all of them."""
    cid = make_channel(conn)
    make_lane(conn, channel_id=cid, min_depth=6, target=6, cadence=INTERVAL)
    library(conn, cid)
    hand_scheduled(conn, cid, slot(1, hour_utc=17))  # Jun 1 13:00 local, between walk steps

    made = run_autofill(conn, config, NOW)

    assert made == 5, "six slots of horizon, one already covered by the hand send"
