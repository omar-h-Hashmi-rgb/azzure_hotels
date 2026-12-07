#!/usr/bin/env python3
"""Decision tests for the hotel runner. No network."""

import unittest

from bot import (
    choose_room,
    classify_message,
    empty_policy,
    parse_comment,
    parse_notice,
    rank_dirty,
)


def room(number, clean=True, occupied_by=None, cleaner_inside=False):
    last = number % 10
    kind = "single" if last in (1, 2) else "double" if last in (3, 4) else "family"
    return {
        "room": number,
        "floor": number // 100,
        "type": kind,
        "occupied_by": occupied_by,
        "clean": clean,
        "cleaner_inside": cleaner_inside,
    }


def guest(booking_id, name, kind, step_free=False, comment="", status="arrived", assigned=None):
    return {
        "booking_id": booking_id,
        "guest": name,
        "room_type": kind,
        "children": 0,
        "step_free": step_free,
        "status": status,
        "room": assigned,
        "comment": comment,
        "arrival": 9 * 60,
        "prefs": parse_comment(comment, kind, step_free),
        "wants_move": False,
    }


def all_rooms():
    return [room(floor * 100 + n) for floor in range(1, 5) for n in range(1, 6)]


class HotelRules(unittest.TestCase):
    def test_exact_size_beats_a_bigger_room(self):
        choice, _ = choose_room(guest(1, "Ines Quinn", "single"), all_rooms(), [], empty_policy(), 9 * 60)
        self.assertIn(choice % 10, (1, 2))

    def test_step_free_stays_on_floor_1(self):
        choice, _ = choose_room(
            guest(2, "Noah Xu", "single", step_free=True), all_rooms(), [], empty_policy(), 9 * 60
        )
        self.assertIn(choice, (101, 102))

    def test_never_assigns_a_smaller_room(self):
        choice, _ = choose_room(guest(3, "Bella Costa", "family"), all_rooms(), [], empty_policy(), 9 * 60)
        self.assertEqual(choice % 10, 5)

    def test_high_floor_comment(self):
        choice, _ = choose_room(
            guest(4, "Chen Rossi", "single", comment="Please put us on a high floor."),
            all_rooms(),
            [],
            empty_policy(),
            9 * 60,
        )
        self.assertIn(choice, (401, 402))

    def test_ground_floor_comment_is_hard(self):
        choice, _ = choose_room(
            guest(5, "Umar Okafor", "double", comment="I need a ground floor room, I cannot do stairs."),
            all_rooms(),
            [],
            empty_policy(),
            9 * 60,
        )
        self.assertIn(choice, (103, 104))

    def test_skips_dirty_occupied_and_reserved(self):
        rooms = all_rooms()
        for item in rooms:
            if item["room"] in (401, 402):
                item["clean"] = False
            if item["room"] == 301:
                item["occupied_by"] = "Someone Else"
        other = guest(9, "Held Guest", "single", assigned=302)
        choice, _ = choose_room(guest(6, "Vera Zhang", "single"), rooms, [other], empty_policy(), 9 * 60)
        self.assertNotIn(choice, (401, 402, 301, 302))
        self.assertIn(choice % 10, (1, 2))

    def test_keeps_a_suitable_room(self):
        rooms = all_rooms()
        rooms = [room(item["room"], occupied_by="Jack Jones" if item["room"] == 204 else None) for item in rooms]
        choice, reason = choose_room(
            guest(7, "Jack Jones", "double", assigned=204), rooms, [], empty_policy(), 10 * 60
        )
        self.assertEqual(choice, 204)
        self.assertIn("already", reason)

    def test_does_not_keep_a_dirty_unoccupied_assignment(self):
        rooms = [room(item["room"], clean=item["room"] != 201) for item in all_rooms()]
        choice, _ = choose_room(guest(8, "Farid Ito", "single", assigned=201), rooms, [], empty_policy(), 10 * 60)
        self.assertNotEqual(choice, 201)
        self.assertTrue(choice)

    def test_saves_floor_1_single_for_step_free_guest(self):
        rooms = [room(101), room(201, clean=True)]
        later = guest(11, "Step Guest", "single", step_free=True, status="booked")
        later["arrival"] = 9 * 60 + 30
        choice, _ = choose_room(guest(10, "Dev Hughes", "single"), rooms, [later], empty_policy(), 9 * 60)
        self.assertEqual(choice, 201)

    def test_refund_escalates_and_does_not_promise_money(self):
        result = classify_message("This is unacceptable. I want my money back.")
        self.assertTrue(result["escalate"])
        self.assertIn("refund", result["topics"])
        self.assertNotRegex(result["text"].lower(), r"you will (get|receive)|i will refund|we have refunded")

    def test_safety_escalates(self):
        result = classify_message("There is smoke in the room and my partner cannot breathe.")
        self.assertTrue(result["escalate"])
        self.assertIn("safety", result["topics"])
        self.assertIn("room_problem", result["topics"])

    def test_noise_and_question_do_not_escalate(self):
        result = classify_message("What time is breakfast? The corridor is very noisy.")
        self.assertFalse(result["escalate"])
        self.assertIn("noise", result["topics"])
        self.assertIn("question", result["topics"])

    def test_broken_air_con_asks_for_repair(self):
        result = classify_message("The air conditioning is not working.")
        self.assertTrue(result["repair"])
        self.assertFalse(result["escalate"])
        self.assertIn("room_problem", result["topics"])

    def test_dirty_room_asks_for_a_move_not_a_repair(self):
        result = classify_message("The room is dirty and there is hair in the bathroom.")
        self.assertFalse(result["repair"])
        self.assertTrue(result["move_request"])

    def test_notice_closes_a_floor(self):
        policy = parse_notice(
            "Power cut on floor 4. Move all guests off floor 4 before 15:00 and do not use those rooms."
        )
        self.assertIn(4, policy["block_floors"])
        self.assertIn(4, policy["vacate_floors"])
        self.assertEqual(policy["deadline"], "15:00")

    def test_notice_pipe_blocks_one_room(self):
        policy = parse_notice("A pipe has burst in room 304. Move the guest out by 13:00 and do not use that room.")
        self.assertIn(304, policy["block_rooms"])
        self.assertIn(304, policy["vacate_rooms"])
        self.assertIn(304, policy["unsafe_rooms"])
        self.assertEqual(policy["deadline"], "13:00")

    def test_notice_one_cleaner(self):
        policy = parse_notice("You only have one cleaner for the rest of the day.")
        self.assertEqual(policy["max_cleaners"], 1)

    def test_stairs_notice_does_not_close_floor_1(self):
        policy = parse_notice("The lift is out of order. Please move guests who cannot manage stairs to floor 1 by 14:30.")
        self.assertNotIn(1, policy["block_floors"])
        self.assertNotIn(1, policy["vacate_floors"])
        self.assertEqual(policy["deadline"], "14:30")

    def test_cleaner_skips_occupied_rooms(self):
        rooms = [room(101, clean=False, occupied_by="Noah Xu"), room(102, clean=False), room(103, clean=True)]
        order = rank_dirty(rooms, {"102": 8 * 60}, 9 * 60, set(), empty_policy())
        self.assertEqual(order, [102])


if __name__ == "__main__":
    unittest.main()
