#!/usr/bin/env python3
"""Run one Azzurro Hotels day against the hotel API.

Start the day on the task page first, put your key in .env, then:

    python3 bot.py

The loop polls events, rooms, bookings and status. It assigns a free clean
suitable room, keeps two cleaners and one repair person busy, replies to
every guest message, and applies a mid-day notice before its deadline.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DEFAULT = "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1"
ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "state.json"
LOG_PATH = ROOT / "hotel.log"
CONTROL_PATH = ROOT / "control.json"

TYPE_RANK = {"single": 1, "double": 2, "family": 3}
VALID_ROOMS = {floor * 100 + n for floor in range(1, 5) for n in range(1, 6)}
ARRIVED = {"arrived", "checked_in", "checked-in", "in_house", "inhouse", "staying", "occupied", "here"}
UPCOMING = {"booked", "confirmed", "reserved", "pending", "expected", "due", "hold"}
TERMINAL = {"checked_out", "checked-out", "departed", "left", "cancelled", "canceled", "no_show", "noshow"}
TOPICS = ("room_problem", "noise", "late_arrival", "early_checkin", "refund", "lost_property", "safety", "question")


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def clock_minutes(value) -> int | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    match = re.search(r"(\d{1,2})[:.](\d{2})", text)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if "pm" in text and hour < 12:
            hour += 12
        if "am" in text and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour * 60 + minute
    match = re.search(r"\b(\d{1,2})\s*(am|pm)\b", text)
    if match:
        hour = int(match.group(1))
        if match.group(2) == "pm" and hour < 12:
            hour += 12
        if match.group(2) == "am" and hour == 12:
            hour = 0
        return hour * 60
    return None


def format_clock(minutes: int | None) -> str:
    if minutes is None:
        return "--:--"
    minutes = max(0, min(minutes, 23 * 60 + 59))
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def canonical_type(raw, room_number: int) -> str:
    text = str(raw or "").lower()
    for name in TYPE_RANK:
        if name in text:
            return name
    last = int(room_number) % 10
    if last in (1, 2):
        return "single"
    if last in (3, 4):
        return "double"
    return "family"


def room_floor(room_number: int) -> int:
    return int(room_number) // 100


def truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return bool(value)


def occupied(value) -> bool:
    return value not in (None, "", 0, False, "0", "none", "null", "free")


def same_person(occupant, guest_name, booking_id) -> bool:
    if not occupied(occupant):
        return False
    text = str(occupant).strip().lower()
    if guest_name and text == str(guest_name).strip().lower():
        return True
    if booking_id is not None and text == str(booking_id).strip().lower():
        return True
    return False


class Prefs:
    def __init__(self, min_type: str, step_free: bool):
        self.min_type = min_type if min_type in TYPE_RANK else "single"
        self.hard_floor = 1 if step_free else None
        self.min_floor = None
        self.max_floor = None
        self.avoid_floors: set[int] = set()
        self.prefer_floor = None
        self.prefer_high = False
        self.prefer_low = False
        self.quiet = False
        self.prefer_room = None
        self.hard_room = None
        self.avoid_rooms: set[int] = set()
        self.near_room = None
        self.near_name = None

    def hard_ok(self, room: dict) -> bool:
        number = int(room["room"])
        floor = int(room["floor"])
        if self.hard_floor is not None and floor != self.hard_floor:
            return False
        if self.min_floor is not None and floor < self.min_floor:
            return False
        if self.max_floor is not None and floor > self.max_floor:
            return False
        if floor in self.avoid_floors:
            return False
        if TYPE_RANK[room["type"]] < TYPE_RANK[self.min_type]:
            return False
        if self.hard_room is not None and number != self.hard_room:
            return False
        if number in self.avoid_rooms:
            return False
        return True


def parse_comment(comment: str | None, room_type: str, step_free: bool) -> Prefs:
    prefs = Prefs(room_type, step_free)
    text = (comment or "").strip()
    if not text:
        return prefs
    low = text.lower()

    if re.search(
        r"wheelchair|step[-\s]?free|cannot (do|use|manage|climb) (the )?stairs|can't (do|use|manage|climb) (the )?stairs|"
        r"no stairs|unable to (use|climb) (the )?stairs|mobility|walking frame|ground floor|first floor",
        low,
    ):
        prefs.hard_floor = 1

    if re.search(r"afraid of heights|fear of heights|scared of heights|not too high|no higher than", low):
        prefs.max_floor = 2
    match = re.search(r"no higher than floor\s*([1-4])", low)
    if match:
        prefs.max_floor = int(match.group(1))
    min_floor_match = re.search(r"(?:floor\s*([1-4])\s*(?:or higher|or above|\+)|(?:at least|minimum)\s*floor\s*([1-4]))", low)
    if min_floor_match:
        prefs.min_floor = int(min_floor_match.group(1) or min_floor_match.group(2))

    for match in re.finditer(r"(?:not|avoid|don't put me on|do not put me on)\s+floor\s*([1-4])", low):
        prefs.avoid_floors.add(int(match.group(1)))

    must_floor = re.search(r"\b(?:must|only|need|needs|required)\b.{0,40}\bfloor\s*([1-4])", low)
    if not must_floor:
        must_floor = re.search(r"\bfloor\s*([1-4])\b.{0,30}\b(?:only|required|must)\b", low)
    if must_floor:
        prefs.hard_floor = int(must_floor.group(1))

    soft_floor = re.search(r"\b(?:prefer|ideally|would like|would love|if possible)\b.{0,40}\bfloor\s*([1-4])", low)
    if soft_floor and prefs.hard_floor is None:
        prefs.prefer_floor = int(soft_floor.group(1))

    if re.search(r"high floor|top floor|upper floor|highest floor|a view|with a view", low):
        prefs.prefer_high = True
    if re.search(r"low floor|lower floor", low) and prefs.hard_floor is None:
        prefs.prefer_low = True
    if re.search(r"quiet|light sleeper|away from the (lift|elevator|ice)|not next to the (lift|elevator)", low):
        prefs.quiet = True

    if re.search(r"\b(need|needs|must have|only)\b.{0,30}\bfamily\b", low) or re.search(r"\bfamily room\b", low):
        if re.search(r"\b(need|needs|must|only|please)\b", low):
            prefs.min_type = "family"
    elif re.search(r"\b(need|needs|must have|only)\b.{0,30}\bdouble\b", low):
        if TYPE_RANK[prefs.min_type] < TYPE_RANK["double"]:
            prefs.min_type = "double"
    elif re.search(r"\b(bigger|larger)\s+(bed|room)\b", low):
        if prefs.min_type == "single":
            prefs.min_type = "double"
        elif prefs.min_type == "double":
            prefs.min_type = "family"

    room_match = re.search(r"\broom\s*([1-4]0[1-5])\b", low)
    if room_match:
        number = int(room_match.group(1))
        window = low[max(0, room_match.start() - 24) : room_match.end() + 24]
        if re.search(r"\b(only|must|exactly)\b", window):
            prefs.hard_room = number
        elif re.search(r"\b(not|avoid|don't|do not)\b", window):
            prefs.avoid_rooms.add(number)
        else:
            prefs.prefer_room = number

    near = re.search(r"\b(?:next to|beside|adjacent to|adjoining|connecting to)\s+room\s*([1-4]0[1-5])\b", low)
    if near:
        prefs.near_room = int(near.group(1))
    named = re.search(
        r"\b(?:next to|beside|near|with|friends with|same floor as)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)",
        text,
    )
    if named:
        prefs.near_name = named.group(1).strip()
    return prefs


def _topic_list(*names: str) -> list[str]:
    seen = []
    for name in names:
        if name in TOPICS and name not in seen:
            seen.append(name)
    return seen or ["question"]


def classify_message(text: str) -> dict:
    raw = (text or "").strip()
    low = raw.lower()
    topics: list[str] = []

    safety = bool(
        re.search(
            r"\b(hurt|injured|injury|bleeding|blood|unconscious|can't breathe|cannot breathe|can not breathe|"
            r"choking|ambulance|poison|electroc|electric shock|sparking|fire|flames|gas leak|smell of gas|"
            r"carbon monoxide|assault|attacked|intruder|weapon|chest pain|heart attack|fell down|fallen|"
            r"i fell|burnt|burned|burning( smell)?|sparks|unsafe|in danger|emergency)\b",
            low,
        )
    )
    if re.search(r"\bsmoke\b", low) and not re.search(r"smoke alarm (is )?(beeping|chirping|low battery)", low):
        safety = True
    refund = bool(
        re.search(
            r"\b(refund|money back|compensat|reimburse|overcharged|charged twice|want my money|free night|"
            r"not paying|partial refund|give me (a )?discount)\b",
            low,
        )
    )
    noise = bool(re.search(r"\b(noise|noisy|loud|can't sleep|cannot sleep|party|banging|music|shouting|screaming|yelling)\b", low))
    late = bool(re.search(r"\b(late|delayed|won't arrive|will not arrive|arriving later|land at|lands at)\b", low))
    early = bool(
        re.search(
            r"\bearly\b.{0,30}\b(check[\s-]?in|arrival|arrive)\b|\b(check[\s-]?in|arrive|arrival) early\b|\bearlier than\b",
            low,
        )
    )
    lost = bool(re.search(r"\b(left behind|forgotten|forgot|lost my|lost a|charger|umbrella left|still in the room)\b", low))
    broken = bool(
        re.search(
            r"(broken|not working|isn't working|is not working|doesn't work|does not work|won't work|will not work|"
            r"leaking|leak|flood|no hot water|no water|won't flush|will not flush|blocked toilet|toilet (is )?blocked|"
            r"shower (is )?(cold|broken)|air[\s-]?con|air conditioning|\ba/?c\b|heating|heater|no power|"
            r"lock (is )?(broken|jammed)|won't lock|door won't|window won't|safe won't|tv (is )?(dead|broken)|"
            r"wifi (is )?(down|broken|not working)|wi-fi (is )?(down|not working))",
            low,
        )
    )
    dirty = bool(re.search(r"\b(dirty|not clean|unclean|stained|filthy|hair in|smell(s|y)?|stinks)\b", low))
    move_request = bool(
        re.search(r"\b(move me|change rooms?|another room|different room|switch rooms?|can i move)\b", low)
    ) or dirty
    room_problem = broken or dirty or bool(
        re.search(r"\b(cold|freezing|too hot|damp|mould|mold|dripping|smoke|fire|gas|flood|sparking)\b", low)
    )

    if room_problem:
        topics.append("room_problem")
    if noise:
        topics.append("noise")
    if late:
        topics.append("late_arrival")
    if early:
        topics.append("early_checkin")
    if refund:
        topics.append("refund")
    if lost:
        topics.append("lost_property")
    if safety:
        topics.append("safety")
    if "?" in raw or re.search(r"\b(what|when|where|how|do you|can i|is there|what time)\b", low):
        topics.append("question")

    parts = []
    if safety:
        parts.append(
            "I am sorry. If you might be hurt or in danger, please leave the room and tell reception straight away. "
            "A manager has been told and will take this on now."
        )
    if refund:
        parts.append(
            "I am sorry this has gone wrong. Only a manager can agree to give money back, so I have passed this to them. "
            "I cannot promise that."
        )
    if room_problem and not safety:
        parts.append("I am sorry about the problem in your room.")
    if noise:
        parts.append("I am sorry about the noise. We are looking into it now.")
    if lost:
        parts.append("Thank you for telling us. We will check, and anything we find will be kept at reception.")
    if early:
        parts.append("Thank you for asking to check in early.")
    if late:
        parts.append("Thank you for letting us know you will be late. Your booking stays in place.")
    if not parts:
        if re.search(r"\b(thank you|thanks)\b", low):
            parts.append("You are very welcome. Message us if you need anything else.")
        else:
            parts.append("Thank you for the message. We have noted it, and reception can help with the details.")

    return {
        "topics": _topic_list(*topics),
        "escalate": safety or refund,
        "repair": broken,
        "move_request": move_request or (safety and bool(re.search(r"\b(smoke|fire|gas|flood|spark)\b", low))),
        "early": early,
        "late": late,
        "text": " ".join(parts),
    }


def _sentence_floors(sentence: str) -> set[int]:
    floors = set()
    words = {"ground": 1, "first": 1, "second": 2, "third": 3, "fourth": 4}
    for word, number in words.items():
        if re.search(rf"\b{word}\s+floor\b", sentence):
            floors.add(number)
    for match in re.finditer(r"\bfloors?\s+([1-4](?:\s*,\s*[1-4]|\s+and\s+[1-4]|\s*[-–to]+\s*[1-4])*)", sentence):
        floors.update(int(n) for n in re.findall(r"[1-4]", match.group(1)))
    for match in re.finditer(r"\bfloor\s*([1-4])\b", sentence):
        floors.add(int(match.group(1)))
    return {n for n in floors if 1 <= n <= 4}


def _sentence_rooms(sentence: str) -> set[int]:
    rooms = set()
    for match in re.finditer(r"\brooms?\s+([1-4]0[1-5](?:\s*(?:,|and|&)\s*[1-4]0[1-5])*)\b", sentence):
        rooms.update(int(n) for n in re.findall(r"[1-4]0[1-5]", match.group(1)) if int(n) in VALID_ROOMS)
    return rooms


def parse_notice(text: str) -> dict:
    raw = (text or "").strip()
    policy = {
        "deadline": None,
        "block_rooms": set(),
        "block_floors": set(),
        "vacate_rooms": set(),
        "vacate_floors": set(),
        "only_floors": set(),
        "unsafe_rooms": set(),
        "priority_rooms": set(),
        "priority_floors": set(),
        "max_cleaners": None,
        "repair_until": None,
        "summary": raw[:240],
    }
    if not raw:
        return policy
    deadline = re.search(r"\b(?:by|before|until|no later than|at)\s+(\d{1,2}[:.]\d{2})\b", raw, re.I)
    if deadline:
        policy["deadline"] = format_clock(clock_minutes(deadline.group(1)))
    else:
        any_clock = re.search(r"\b(\d{1,2}[:.]\d{2})\b", raw)
        if any_clock and re.search(r"\b(deadline|by then|in time)\b", raw, re.I):
            policy["deadline"] = format_clock(clock_minutes(any_clock.group(1)))

    low_all = raw.lower()
    if re.search(r"\b(one cleaner|only one cleaner|single cleaner|cleaner .{0,40}sick|cleaner .{0,20}gone home)\b", low_all):
        policy["max_cleaners"] = 1
    if re.search(r"\b(no cleaners|both cleaners .{0,30}(sick|off|gone|unavailable)|cleaners are off)\b", low_all):
        policy["max_cleaners"] = 0
    if re.search(r"\bcleaners? (is|are) back\b", low_all):
        policy["max_cleaners"] = 2

    repair_until = re.search(
        r"\b(?:repair|maintenance|engineer).{0,40}\b(?:until|after|back at|from)\s+(\d{1,2}[:.]\d{2})",
        low_all,
    )
    if repair_until:
        policy["repair_until"] = format_clock(clock_minutes(repair_until.group(1)))
    if re.search(r"\b(repair person|maintenance|engineer)\b.{0,40}\b(unavailable|off site|off-site|not available)\b", low_all):
        if policy["repair_until"] is None:
            policy["repair_until"] = policy["deadline"] or "22:00"

    close_words = r"closed|out of order|do not use|don't use|unusable|burst|flood|leak|bed\s?bug|power cut|no power|sewage|contaminated|must be empty|empty and clean"
    move_words = r"\b(move|moved|vacate|relocate|relocated|leave|off the floor|out of)\b"
    reopen_words = r"back in service|reopened|has reopened|is open again|working again|is fixed"
    unsafe_words = r"burst|flood|gas|fire|sewage|spark|electric"
    clean_words = r"\bclean\b"

    for sentence in re.split(r"(?<=[.!;])\s+|\n+", raw):
        low = sentence.lower()
        floors = _sentence_floors(low)
        rooms = _sentence_rooms(low)
        destination = set()
        for match in re.finditer(r"\b(?:to|onto)\s+floor\s*([1-4])\b", low):
            destination.add(int(match.group(1)))
        mentioned_as_problem = floors - destination

        if re.search(reopen_words, low):
            continue
        if re.search(close_words, low):
            policy["block_rooms"].update(rooms)
            policy["block_floors"].update(mentioned_as_problem)
            if re.search(unsafe_words, low):
                policy["unsafe_rooms"].update(rooms)
                for floor in mentioned_as_problem:
                    policy["unsafe_rooms"].update(r for r in VALID_ROOMS if room_floor(r) == floor)
        if re.search(move_words, low):
            policy["vacate_rooms"].update(rooms)
            policy["vacate_floors"].update(mentioned_as_problem)
        if re.search(clean_words, low) and re.search(r"\b(before|by|inspect|inspection|please)\b", low):
            policy["priority_rooms"].update(rooms)
            policy["priority_floors"].update(mentioned_as_problem)
        if re.search(r"\ball guests\b", low) and destination == {1}:
            policy["only_floors"].add(1)
        if re.search(r"\bonly floor\s*([1-4])\b", low):
            policy["only_floors"].add(int(re.search(r"\bonly floor\s*([1-4])\b", low).group(1)))

    if policy["only_floors"]:
        policy["vacate_floors"].update({1, 2, 3, 4} - set(policy["only_floors"]))
        policy["block_floors"].update({1, 2, 3, 4} - set(policy["only_floors"]))
    for floor in list(policy["block_floors"]):
        policy["vacate_floors"].add(floor)
    # A room that cannot be used has to be emptied, even if the notice says so in the next sentence.
    if re.search(r"\b(move|moved|vacate|relocate|relocated|do not use|don't use)\b", low_all):
        policy["vacate_rooms"].update(policy["block_rooms"])
    return policy


def merge_policy(base: dict, extra: dict) -> dict:
    out = {
        "deadline": extra.get("deadline") or base.get("deadline"),
        "block_rooms": set(base.get("block_rooms", [])) | set(extra.get("block_rooms", [])),
        "block_floors": set(base.get("block_floors", [])) | set(extra.get("block_floors", [])),
        "vacate_rooms": set(base.get("vacate_rooms", [])) | set(extra.get("vacate_rooms", [])),
        "vacate_floors": set(base.get("vacate_floors", [])) | set(extra.get("vacate_floors", [])),
        "only_floors": set(extra.get("only_floors") or base.get("only_floors") or []),
        "unsafe_rooms": set(base.get("unsafe_rooms", [])) | set(extra.get("unsafe_rooms", [])),
        "priority_rooms": set(base.get("priority_rooms", [])) | set(extra.get("priority_rooms", [])),
        "priority_floors": set(base.get("priority_floors", [])) | set(extra.get("priority_floors", [])),
        "max_cleaners": base.get("max_cleaners", 2) if extra.get("max_cleaners") is None else extra.get("max_cleaners"),
        "repair_until": extra.get("repair_until") if extra.get("repair_until") is not None else base.get("repair_until"),
        "summary": extra.get("summary") or base.get("summary") or "",
    }
    if out["max_cleaners"] is None:
        out["max_cleaners"] = 2
    return out


def empty_policy() -> dict:
    return {
        "deadline": None,
        "block_rooms": set(),
        "block_floors": set(),
        "vacate_rooms": set(),
        "vacate_floors": set(),
        "only_floors": set(),
        "unsafe_rooms": set(),
        "priority_rooms": set(),
        "priority_floors": set(),
        "max_cleaners": 2,
        "repair_until": None,
        "summary": "",
    }


def apply_control(policy: dict, control: dict) -> dict:
    if not control:
        return policy
    out = dict(policy)
    for key in ("block_rooms", "block_floors", "vacate_rooms", "vacate_floors", "unsafe_rooms", "priority_rooms", "priority_floors"):
        if key in control:
            out[key] = set(int(x) for x in control[key])
    if control.get("only_floors"):
        out["only_floors"] = set(int(x) for x in control["only_floors"])
    if "max_cleaners" in control and control["max_cleaners"] != "":
        out["max_cleaners"] = int(control["max_cleaners"])
    if control.get("repair_until"):
        out["repair_until"] = str(control["repair_until"])
    return out


def room_allowed(room: dict, policy: dict) -> bool:
    number = int(room["room"])
    floor = int(room["floor"])
    if number in policy["block_rooms"] or number in policy["unsafe_rooms"]:
        return False
    if floor in policy["block_floors"]:
        return False
    if policy["only_floors"] and floor not in policy["only_floors"]:
        return False
    return True


def must_leave(room: dict, policy: dict) -> bool:
    return int(room["room"]) in policy["vacate_rooms"] or int(room["floor"]) in policy["vacate_floors"] or not room_allowed(room, policy)


def choose_room(guest: dict, rooms: list[dict], bookings: list[dict], policy: dict, now: int) -> tuple[int | None, str]:
    prefs = guest["prefs"]
    reserved = set()
    for other in bookings:
        if other["booking_id"] == guest["booking_id"]:
            continue
        if other["status"] in TERMINAL:
            continue
        if other.get("room"):
            reserved.add(int(other["room"]))
    current = int(guest["room"]) if guest.get("room") else None

    def free_for_guest(room: dict) -> bool:
        number = int(room["room"])
        if number == current:
            return True
        if number in reserved:
            return False
        if room.get("cleaner_inside"):
            return False
        if occupied(room.get("occupied_by")) and not same_person(room.get("occupied_by"), guest.get("guest"), guest["booking_id"]):
            return False
        return True

    def hard_room_ok(room: dict) -> bool:
        return room_allowed(room, policy) and prefs.hard_ok(room)

    if current is not None:
        current_room = next((r for r in rooms if int(r["room"]) == current), None)
        staying = bool(
            current_room
            and same_person(current_room.get("occupied_by"), guest.get("guest"), guest["booking_id"])
        )
        if (
            current_room
            and hard_room_ok(current_room)
            and not must_leave(current_room, policy)
            and not guest.get("wants_move")
            and (staying or current_room.get("clean"))
        ):
            return current, "already in a suitable room"

    candidates = []
    for room in rooms:
        if not free_for_guest(room) or not hard_room_ok(room):
            continue
        if not room.get("clean"):
            continue
        if int(room["room"]) in policy["unsafe_rooms"]:
            continue
        candidates.append(room)
    if not candidates:
        return None, "no free clean suitable room"

    protected = _protect_scarce(guest, rooms, bookings, policy, now)

    def score(room: dict) -> float:
        number = int(room["room"])
        floor = int(room["floor"])
        gap = TYPE_RANK[room["type"]] - TYPE_RANK[prefs.min_type]
        value = 100 - gap * 35
        if prefs.hard_room and number == prefs.hard_room:
            value += 400
        if prefs.prefer_room and number == prefs.prefer_room:
            value += 180
        if prefs.prefer_floor and floor == prefs.prefer_floor:
            value += 90
        if prefs.prefer_high:
            value += floor * 22
        elif prefs.prefer_low:
            value += (5 - floor) * 18
        if prefs.quiet:
            value += floor * 10
            if number % 10 in (1, 5):
                value += 16
            if number % 10 == 5:
                value += 8
        if prefs.near_room:
            same_floor = floor == room_floor(prefs.near_room)
            distance = abs((number % 10) - (prefs.near_room % 10))
            if same_floor and distance == 1:
                value += 140
            elif same_floor:
                value += 40
        if number in protected and not (guest.get("step_free") or prefs.hard_floor == 1):
            value -= 120
        if not prefs.prefer_high and not prefs.quiet and not prefs.prefer_floor:
            value -= number / 1000
        return value

    best = max(candidates, key=score)
    reason = f"{best['type']} on floor {best['floor']}"
    if prefs.hard_floor:
        reason += f", floor {prefs.hard_floor} required"
    elif prefs.prefer_high:
        reason += ", high floor from the comment"
    elif prefs.quiet:
        reason += ", quiet room from the comment"
    elif TYPE_RANK[best["type"]] == TYPE_RANK[prefs.min_type]:
        reason += ", exact size"
    else:
        reason += ", larger than booked"
    return int(best["room"]), reason


def _protect_scarce(guest, rooms, bookings, policy, now) -> set[int]:
    protected = set()
    for other in bookings:
        if other["booking_id"] == guest["booking_id"] or other["status"] in TERMINAL:
            continue
        arrival = other.get("arrival")
        soon = other["status"] in ARRIVED or (arrival is not None and 0 <= arrival - now <= 120)
        if not soon:
            continue
        options = []
        for room in rooms:
            if not room.get("clean") or room.get("cleaner_inside"):
                continue
            if occupied(room.get("occupied_by")):
                continue
            if not room_allowed(room, policy) or not other["prefs"].hard_ok(room):
                continue
            options.append(int(room["room"]))
        if len(options) == 1:
            protected.add(options[0])
    return protected


def rank_dirty(rooms: list[dict], dirty_since: dict, now: int, needed: set[int], policy: dict) -> list[int]:
    scored = []
    for room in rooms:
        number = int(room["room"])
        if room.get("clean") or room.get("cleaner_inside"):
            continue
        if occupied(room.get("occupied_by")):
            continue
        if number in policy["unsafe_rooms"]:
            continue
        age = now - int(dirty_since.get(str(number), dirty_since.get(number, now - 90)))
        value = age
        if 240 - age <= 50:
            value += 2000
        if number in needed:
            value += 800
        if number in policy["priority_rooms"] or int(room["floor"]) in policy["priority_floors"]:
            value += 900
        scored.append((value, number))
    scored.sort(reverse=True)
    return [number for _, number in scored]


class HotelAPI:
    def __init__(self, base: str, key: str):
        self.base = base.rstrip("/")
        self.key = key
        self.hotel_time = "06:00"
        self._next_at = 0.0
        self.requests = 0

    def get(self, path: str) -> dict:
        return self._send("GET", path, None)

    def post(self, path: str, body: dict) -> dict:
        return self._send("POST", path, body)

    def _send(self, method: str, path: str, body: dict | None) -> dict:
        wait = self._next_at - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._next_at = time.monotonic() + 0.22
        url = self.base + path
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.key}")
        req.add_header("Accept", "application/json")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        delay = 0.4
        last_error = None
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=20) as res:
                    raw = res.read().decode("utf-8")
                    self.requests += 1
                payload = json.loads(raw) if raw else {}
                if isinstance(payload, dict) and payload.get("hotel_time"):
                    self.hotel_time = str(payload["hotel_time"])
                return payload if isinstance(payload, dict) else {"data": payload}
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                self.requests += 1
                if exc.code == 401:
                    raise SystemExit("The hotel rejected the key. Check HOTEL_API_KEY in .env.") from exc
                if exc.code in (409, 400, 422):
                    return {"ok": False, "status": exc.code, "error": detail, "hotel_time": self.hotel_time}
                last_error = f"HTTP {exc.code}: {detail}"
                if exc.code not in (429, 500, 502, 503, 504):
                    return {"ok": False, "status": exc.code, "error": detail, "hotel_time": self.hotel_time}
            except Exception as exc:  # network, timeout, bad JSON
                last_error = str(exc)
            time.sleep(delay)
            delay = min(delay * 2, 8)
            wait = self._next_at - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._next_at = time.monotonic() + 0.22
        return {"ok": False, "error": last_error or "request failed", "hotel_time": self.hotel_time}


def _list_of(payload: dict, *keys: str) -> list:
    if isinstance(payload, list):
        return payload
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            return list(value.values())
    return []


def normalize_room(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    number = raw.get("room", raw.get("number", raw.get("id")))
    try:
        number = int(number)
    except (TypeError, ValueError):
        return None
    floor = raw.get("floor", room_floor(number))
    try:
        floor = int(floor)
    except (TypeError, ValueError):
        floor = room_floor(number)
    clean = raw["clean"] if "clean" in raw else True
    return {
        "room": number,
        "floor": floor,
        "type": canonical_type(raw.get("type"), number),
        "occupied_by": raw.get("occupied_by"),
        "clean": bool(clean) if not isinstance(clean, str) else truthy(clean),
        "cleaner_inside": truthy(raw.get("cleaner_inside")),
    }


def normalize_booking(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    booking_id = raw.get("booking_id", raw.get("id"))
    if booking_id is None:
        return None
    room = raw.get("room")
    try:
        room = int(room) if room not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        room = None
    status = str(raw.get("status") or "booked").strip().lower().replace(" ", "_")
    room_type = canonical_type(raw.get("room_type") or raw.get("type"), room or 1)
    children = raw.get("children") or 0
    try:
        children = int(children)
    except (TypeError, ValueError):
        children = 0
    step_free = truthy(raw.get("step_free"))
    return {
        "booking_id": booking_id,
        "guest": raw.get("guest") or raw.get("name") or str(booking_id),
        "room_type": room_type,
        "children": children,
        "step_free": step_free,
        "nights": raw.get("nights"),
        "status": status,
        "room": room,
        "comment": raw.get("comment") or "",
        "arrival": clock_minutes(raw.get("arrival_time") or raw.get("arrival")),
        "checkout": clock_minutes(raw.get("checkout_due") or raw.get("checkout")),
        "prefs": parse_comment(raw.get("comment") or "", room_type, step_free),
    }


class Engine:
    def __init__(self, api: HotelAPI):
        self.api = api
        self.after = 0
        self.bookings: dict = {}
        self.rooms: list[dict] = []
        self.replied: set[str] = set()
        self.repair_queue: list[dict] = []
        self.repair_inflight: dict | None = None
        self.clean_inflight: set[int] = set()
        self.dirty_since: dict[str, int] = {}
        self.arrived_at: dict[str, int] = {}
        self.early: set[str] = set()
        self.wants_move: set[str] = set()
        self.policy = empty_policy()
        self.notices: list[str] = []
        self.seen_events: set[str] = set()
        self.pending_messages: list[dict] = []
        self._status_tick = 0
        self._booking_tick = 0
        self._llm_tried: set[str] = set()
        self.load()

    def now(self) -> int:
        return clock_minutes(self.api.hotel_time) or 6 * 60

    def log(self, message: str) -> None:
        line = f"{self.api.hotel_time}  {message}"
        print(line, flush=True)
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def load(self) -> None:
        if not STATE_PATH.exists():
            return
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return
        self.after = data.get("after", 0)
        self.replied = set(map(str, data.get("replied", [])))
        self.repair_queue = data.get("repair_queue", [])
        self.repair_inflight = data.get("repair_inflight")
        self.clean_inflight = set(data.get("clean_inflight", []))
        self.dirty_since = {str(k): int(v) for k, v in data.get("dirty_since", {}).items()}
        self.arrived_at = {str(k): int(v) for k, v in data.get("arrived_at", {}).items()}
        self.early = set(map(str, data.get("early", [])))
        self.wants_move = set(map(str, data.get("wants_move", [])))
        self.pending_messages = data.get("pending_messages", [])
        self.notices = data.get("notices", [])
        self.seen_events = set(map(str, data.get("seen_events", [])))
        saved = data.get("bookings", [])
        for raw in saved:
            booking = normalize_booking(raw)
            if booking:
                self.bookings[str(booking["booking_id"])] = booking
        self.policy = self._policy_from_json(data.get("policy"))

    def save(self) -> None:
        bookings = []
        for booking in self.bookings.values():
            item = dict(booking)
            item.pop("prefs", None)
            bookings.append(item)
        payload = {
            "after": self.after,
            "replied": sorted(self.replied),
            "repair_queue": self.repair_queue,
            "repair_inflight": self.repair_inflight,
            "clean_inflight": sorted(self.clean_inflight),
            "dirty_since": self.dirty_since,
            "arrived_at": self.arrived_at,
            "early": sorted(self.early),
            "wants_move": sorted(self.wants_move),
            "pending_messages": self.pending_messages,
            "notices": self.notices,
            "seen_events": sorted(self.seen_events)[-400:],
            "bookings": bookings,
            "policy": self._policy_to_json(self.policy),
        }
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(STATE_PATH)

    @staticmethod
    def _policy_to_json(policy: dict) -> dict:
        out = {}
        for key, value in policy.items():
            out[key] = sorted(value) if isinstance(value, set) else value
        return out

    @staticmethod
    def _policy_from_json(raw: dict | None) -> dict:
        policy = empty_policy()
        if not raw:
            return policy
        for key in ("block_rooms", "block_floors", "vacate_rooms", "vacate_floors", "only_floors", "unsafe_rooms", "priority_rooms", "priority_floors"):
            policy[key] = set(raw.get(key) or [])
        policy["deadline"] = raw.get("deadline")
        policy["max_cleaners"] = 2 if raw.get("max_cleaners") is None else raw.get("max_cleaners")
        policy["repair_until"] = raw.get("repair_until")
        policy["summary"] = raw.get("summary") or ""
        return policy

    def tick(self) -> bool:
        status = None
        self._status_tick += 1
        if self._status_tick % 6 == 1:
            status = self.api.get("/status")
            if self._finished(status):
                self.log("The day has finished.")
                return False
        self._pull_events()
        self._booking_tick += 1
        rooms_payload = self.api.get("/rooms")
        self._take_rooms(rooms_payload)
        if self._booking_tick % 3 == 1:
            self._take_bookings(self.api.get("/bookings"))
        self._load_control()
        self._reply_all()
        self._dispatch_repair()
        self._assign_all()
        self._dispatch_clean()
        self.save()
        return True

    @staticmethod
    def _finished(status: dict | None) -> bool:
        if not status:
            return False
        if status.get("finished") is True or status.get("done") is True or status.get("complete") is True:
            return True
        text = str(status.get("status") or status.get("state") or "").lower()
        return text in {"finished", "complete", "completed", "closed", "ended"}

    def _pull_events(self) -> None:
        pages = 0
        while pages < 12:
            pages += 1
            payload = self.api.get(f"/events?after={self.after}")
            events = _list_of(payload, "events", "data", "items")
            nxt = payload.get("next", payload.get("cursor", payload.get("after")))
            if not events:
                if nxt is not None:
                    self.after = nxt
                return
            for event in events:
                self._apply_event(event)
            if nxt is None:
                last = events[-1].get("event_id")
                if last is not None:
                    self.after = last
                return
            if nxt == self.after:
                return
            self.after = nxt
            if len(events) < 50:
                return

    def _apply_event(self, event: dict) -> None:
        if not isinstance(event, dict):
            return
        event_id = str(event.get("event_id", ""))
        if event_id and event_id in self.seen_events:
            return
        if event_id:
            self.seen_events.add(event_id)
        kind = str(event.get("type") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if isinstance(event.get("data"), str):
            data = {"text": event.get("data")}
        when = clock_minutes(event.get("occurred_at")) or self.now()
        if kind == "booking.created":
            booking = normalize_booking(data if data.get("booking_id") or data.get("id") else {**data})
            if booking:
                self.bookings[str(booking["booking_id"])] = booking
                self.log(f"Booking {booking['booking_id']} for {booking['guest']} ({booking['room_type']}).")
        elif kind == "booking.changed":
            self._change_booking(data)
        elif kind == "booking.cancelled":
            self._set_status(data.get("booking_id"), "cancelled")
            self.log(f"Booking {data.get('booking_id')} cancelled.")
        elif kind == "guest.arrived":
            booking_id = data.get("booking_id")
            self._set_status(booking_id, "arrived")
            self.arrived_at[str(booking_id)] = when
            guest = self.bookings.get(str(booking_id), {}).get("guest", booking_id)
            self.log(f"{guest} arrived.")
        elif kind == "guest.checked_out":
            booking_id = data.get("booking_id")
            room = data.get("room")
            self._set_status(booking_id, "checked_out")
            try:
                room_number = int(room)
            except (TypeError, ValueError):
                room_number = self.bookings.get(str(booking_id), {}).get("room")
            if room_number:
                self.dirty_since[str(int(room_number))] = when
            guest = self.bookings.get(str(booking_id), {}).get("guest", booking_id)
            self.log(f"{guest} left room {room_number}.")
        elif kind == "message.received":
            self._queue_message(data, when)
        elif kind == "cleaning.finished":
            try:
                room_number = int(data.get("room"))
            except (TypeError, ValueError):
                return
            self.clean_inflight.discard(room_number)
            self.dirty_since.pop(str(room_number), None)
            self.log(f"Room {room_number} is clean.")
        elif kind == "repair.finished":
            try:
                room_number = int(data.get("room"))
            except (TypeError, ValueError):
                room_number = None
            self.repair_inflight = None
            self.repair_queue = [job for job in self.repair_queue if job.get("room") != room_number]
            self.log(f"Repair finished in room {room_number}.")
        elif kind == "notice":
            text = data.get("text") or data.get("notice") or event.get("data") or ""
            self._apply_notice(str(text))
        elif kind:
            self.log(f"Event {kind}.")

    def _change_booking(self, data: dict) -> None:
        booking_id = data.get("booking_id", data.get("id"))
        if booking_id is None:
            return
        current = self.bookings.get(str(booking_id))
        changes = data.get("changes") if isinstance(data.get("changes"), dict) else data
        merged = dict(current or {})
        merged["booking_id"] = booking_id
        for key, value in changes.items():
            if key in {"changes", "booking_id"}:
                continue
            merged[key] = value
        booking = normalize_booking(merged)
        if not booking:
            return
        if current and current["status"] in ARRIVED | TERMINAL and booking["status"] in UPCOMING:
            booking["status"] = current["status"]
        if current and current.get("room") and not booking.get("room"):
            booking["room"] = current["room"]
        self.bookings[str(booking_id)] = booking
        self.log(f"Booking {booking_id} changed.")

    def _set_status(self, booking_id, status: str) -> None:
        if booking_id is None:
            return
        key = str(booking_id)
        booking = self.bookings.get(key)
        if not booking:
            self.bookings[key] = normalize_booking({"booking_id": booking_id, "status": status, "guest": str(booking_id)})
            return
        booking["status"] = status
        if status in TERMINAL:
            self.wants_move.discard(key)
            self.early.discard(key)

    def _queue_message(self, data: dict, when: int) -> None:
        message_id = data.get("message_id", data.get("id"))
        if message_id is None or str(message_id) in self.replied:
            return
        text = str(data.get("text") or data.get("message") or "")
        booking_id = data.get("booking_id")
        self.pending_messages = getattr(self, "pending_messages", [])
        self.pending_messages.append(
            {"message_id": message_id, "booking_id": booking_id, "text": text, "at": when}
        )
        guest = self.bookings.get(str(booking_id), {}).get("guest", booking_id)
        self.log(f"Message from {guest}: {text}")

    def _take_rooms(self, payload: dict) -> None:
        rooms = []
        for raw in _list_of(payload, "rooms", "data", "items"):
            room = normalize_room(raw)
            if room:
                rooms.append(room)
        if rooms:
            self.rooms = rooms
        now = self.now()
        live = {int(room["room"]) for room in self.rooms}
        for room in self.rooms:
            number = str(int(room["room"]))
            if room["clean"]:
                self.dirty_since.pop(number, None)
                self.clean_inflight.discard(int(number))
            elif number not in self.dirty_since:
                self.dirty_since[number] = now - 90
        self.clean_inflight = {n for n in self.clean_inflight if n in live}

    def _take_bookings(self, payload: dict) -> None:
        for raw in _list_of(payload, "bookings", "data", "items"):
            incoming = normalize_booking(raw)
            if not incoming:
                continue
            key = str(incoming["booking_id"])
            current = self.bookings.get(key)
            if not current:
                self.bookings[key] = incoming
                continue
            rank = {**{name: 1 for name in UPCOMING}, **{name: 2 for name in ARRIVED}, **{name: 3 for name in TERMINAL}}
            if rank.get(incoming["status"], 1) >= rank.get(current["status"], 1):
                current["status"] = incoming["status"]
            for field in ("guest", "room_type", "children", "step_free", "nights", "comment", "arrival", "checkout"):
                if incoming.get(field) not in (None, ""):
                    current[field] = incoming[field]
            current["prefs"] = parse_comment(current.get("comment") or "", current["room_type"], current["step_free"])
            if incoming.get("room") and rank.get(current["status"], 1) < 3:
                current["room"] = incoming["room"]
            self._link_names(current)

    def _link_names(self, booking: dict) -> None:
        name = booking["prefs"].near_name
        if not name or booking["prefs"].near_room:
            return
        target = name.lower()
        for other in self.bookings.values():
            if str(other.get("guest", "")).lower() == target and other.get("room"):
                booking["prefs"].near_room = int(other["room"])
                return

    def _load_control(self) -> None:
        if not CONTROL_PATH.exists():
            return
        try:
            control = json.loads(CONTROL_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            self.log(f"control.json could not be read ({exc}).")
            return
        self.policy = apply_control(self.policy, control)

    def _apply_notice(self, text: str) -> None:
        if not text or text in self.notices:
            return
        self.notices.append(text)
        parsed = parse_notice(text)
        self.policy = merge_policy(self.policy, parsed)
        self.log("NOTICE: " + text)
        if parsed["deadline"]:
            self.log(f"Notice deadline {parsed['deadline']}.")
        self.log(
            "Notice actions: "
            f"block rooms {sorted(parsed['block_rooms']) or '-'}, "
            f"block floors {sorted(parsed['block_floors']) or '-'}, "
            f"vacate rooms {sorted(parsed['vacate_rooms']) or '-'}, "
            f"vacate floors {sorted(parsed['vacate_floors']) or '-'}, "
            f"cleaners {self.policy['max_cleaners']}."
        )
        self._maybe_llm(text)

    def _maybe_llm(self, text: str) -> None:
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not key or text in self._llm_tried:
            return
        self._llm_tried.add(text)
        model = os.environ.get("HOTEL_LLM_MODEL", "gpt-4o-mini")
        url = os.environ.get("HOTEL_LLM_URL", "https://api.openai.com/v1/chat/completions")
        prompt = (
            "Read this hotel notice. Reply with JSON only, using keys "
            "block_rooms, block_floors, vacate_rooms, vacate_floors, only_floors, "
            "unsafe_rooms, priority_rooms, priority_floors, max_cleaners, repair_until, deadline. "
            "Rooms are 101-105, 201-205, 301-305, 401-405. Use [] or null when unknown. "
            "Do not invent a closure that the notice does not state.\n\n"
            + text
        )
        body = json.dumps(
            {
                "model": model,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": "You extract hotel operations from a notice. JSON only."},
                    {"role": "user", "content": prompt},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Authorization", f"Bearer {key}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=8) as res:
                payload = json.loads(res.read().decode("utf-8"))
            content = payload["choices"][0]["message"]["content"]
            match = re.search(r"\{.*\}", content, re.S)
            if not match:
                return
            extra = json.loads(match.group(0))
            cleaned = parse_notice("")
            for field in ("block_rooms", "block_floors", "vacate_rooms", "vacate_floors", "only_floors", "unsafe_rooms", "priority_rooms", "priority_floors"):
                cleaned[field] = {int(x) for x in extra.get(field) or [] if int(x) in VALID_ROOMS or (field.endswith("floors") and int(x) in {1, 2, 3, 4})}
            if extra.get("max_cleaners") is not None:
                cleaned["max_cleaners"] = int(extra["max_cleaners"])
            if extra.get("repair_until"):
                cleaned["repair_until"] = str(extra["repair_until"])
            if extra.get("deadline"):
                cleaned["deadline"] = str(extra["deadline"])
            self.policy = merge_policy(self.policy, cleaned)
            self.log("Notice cross-check from the model was merged.")
        except Exception as exc:
            self.log(f"Notice model was not used ({exc}). The written rules still apply.")

    def _booking_rows(self) -> list[dict]:
        rows = []
        for booking in self.bookings.values():
            self._link_names(booking)
            booking["wants_move"] = str(booking["booking_id"]) in self.wants_move
            rows.append(booking)
        return rows

    def _room_map(self) -> dict[int, dict]:
        return {int(room["room"]): room for room in self.rooms}

    def _reply_all(self) -> None:
        pending = getattr(self, "pending_messages", [])
        if not pending:
            return
        pending.sort(key=lambda item: (0 if classify_message(item["text"])["escalate"] else 1, item["at"]))
        left = []
        for message in pending:
            if str(message["message_id"]) in self.replied:
                continue
            if not self._reply_one(message):
                left.append(message)
        self.pending_messages = left

    def _reply_one(self, message: dict) -> bool:
        result = classify_message(message["text"])
        booking = self.bookings.get(str(message.get("booking_id")))
        room = booking.get("room") if booking else None
        extra = ""
        if result["repair"] and room and int(room) not in self.policy["unsafe_rooms"]:
            self._enqueue_repair(int(room), result["escalate"])
            until = self.policy.get("repair_until")
            if until and self.now() < (clock_minutes(until) or 24 * 60):
                extra = f" Our repair person is unavailable until {until}. The fault is logged and they will come after that."
            elif self.repair_inflight and self.repair_inflight.get("room") != int(room):
                extra = " The repair person is booked and will come to the room as soon as they are free."
            else:
                extra = " The repair person has been sent to the room."
        if result["move_request"]:
            self.wants_move.add(str(message.get("booking_id")))
            extra += " If another suitable clean room is free, we will move you."
        if result["early"] and message.get("booking_id") is not None:
            self.early.add(str(message["booking_id"]))
        text = (result["text"] + extra).strip()
        if re.search(r"\b(you will (get|receive)|i will (refund|give you)|we've refunded|we have refunded)\b", text, re.I):
            text = result["text"]
        payload = self.api.post(
            "/reply",
            {
                "message_id": message["message_id"],
                "text": text,
                "topics": result["topics"],
                "escalate": bool(result["escalate"]),
            },
        )
        if payload.get("ok") is False and payload.get("status") not in (409,):
            self.log(f"Reply to {message['message_id']} failed: {payload.get('error')}")
            return False
        self.replied.add(str(message["message_id"]))
        guest = booking.get("guest") if booking else message.get("booking_id")
        flag = "escalated" if result["escalate"] else "noted"
        self.log(f"Replied to {guest} ({flag}; {', '.join(result['topics'])}).")
        return True

    def _enqueue_repair(self, room: int, urgent: bool) -> None:
        if any(job["room"] == room for job in self.repair_queue):
            return
        if self.repair_inflight and self.repair_inflight.get("room") == room:
            return
        self.repair_queue.append({"room": room, "urgent": urgent, "at": self.now()})
        self.repair_queue.sort(key=lambda job: (0 if job["urgent"] else 1, job["at"]))

    def _dispatch_repair(self) -> None:
        now = self.now()
        until = clock_minutes(self.policy.get("repair_until")) if self.policy.get("repair_until") else None
        if self.repair_inflight:
            started = int(self.repair_inflight.get("started", now))
            if now - started > 70:
                self.log(f"Repair in {self.repair_inflight.get('room')} took too long to confirm. The person is treated as free.")
                self.repair_inflight = None
            else:
                return
        if until is not None and now < until:
            return
        if not self.repair_queue:
            return
        job = self.repair_queue[0]
        room = self._room_map().get(int(job["room"]))
        if room and int(room["room"]) in self.policy["unsafe_rooms"]:
            return
        payload = self.api.post("/repair", {"room": int(job["room"])})
        if payload.get("ok") is False:
            self.log(f"Repair for room {job['room']} was not accepted: {payload.get('error')}")
            if payload.get("status") in (400, 409, 422):
                self.repair_queue.pop(0)
            return
        self.repair_inflight = {"room": int(job["room"]), "started": now}
        self.repair_queue.pop(0)
        self.log(f"Repair person sent to room {job['room']}.")

    def _assign_all(self) -> None:
        now = self.now()
        rows = self._booking_rows()

        def sort_key(booking: dict):
            arrived = booking["status"] in ARRIVED or str(booking["booking_id"]) in self.arrived_at
            early = str(booking["booking_id"]) in self.early
            constrained = 0 if booking["step_free"] or booking["prefs"].hard_floor else 1
            if arrived:
                group = 0
            elif early:
                group = 1
            else:
                group = 2
            return (group, constrained, self.arrived_at.get(str(booking["booking_id"]), booking.get("arrival") or now))

        for booking in sorted(rows, key=sort_key):
            if not self._should_place(booking, now):
                continue
            choice, reason = choose_room(booking, self.rooms, rows, self.policy, now)
            current = int(booking["room"]) if booking.get("room") else None
            if choice is None:
                if booking["status"] in ARRIVED or str(booking["booking_id"]) in self.arrived_at:
                    waited = now - self.arrived_at.get(str(booking["booking_id"]), now)
                    self.log(f"No room yet for {booking['guest']} ({reason}; waited {waited} hotel minutes).")
                continue
            if current == choice and not booking.get("wants_move"):
                continue
            if current == choice:
                continue
            payload = self.api.post("/assign", {"booking_id": booking["booking_id"], "room": choice})
            if payload.get("ok") is False:
                self.log(f"Could not assign {booking['guest']} to {choice}: {payload.get('error')}")
                continue
            if current and current != choice:
                self.dirty_since.setdefault(str(current), now)
            booking["room"] = choice
            booking["wants_move"] = False
            self.wants_move.discard(str(booking["booking_id"]))
            verb = "Moved" if current else "Assigned"
            self.log(f"{verb} {booking['guest']} to room {choice} ({reason}).")

    def _should_place(self, booking: dict, now: int) -> bool:
        if booking["status"] in TERMINAL:
            return False
        room = self._room_map().get(int(booking["room"])) if booking.get("room") else None
        staying = bool(room and same_person(room.get("occupied_by"), booking.get("guest"), booking["booking_id"]))
        dirty_block = bool(room and not room.get("clean") and not staying)
        bad = (
            room is None
            or dirty_block
            or not room_allowed(room, self.policy)
            or not booking["prefs"].hard_ok(room)
            or must_leave(room, self.policy)
        )
        if booking.get("wants_move") and booking["status"] in ARRIVED:
            return True
        if str(booking["booking_id"]) in self.arrived_at or booking["status"] in ARRIVED:
            return bad or room is None
        if str(booking["booking_id"]) in self.early:
            return bad or room is None
        arrival = booking.get("arrival")
        if arrival is not None and 0 <= arrival - now <= 15:
            return bad or room is None
        return False

    def _needed_dirty_rooms(self, now: int) -> set[int]:
        needed = set()
        rows = self._booking_rows()
        for booking in rows:
            if booking["status"] in TERMINAL:
                continue
            waiting = booking["status"] in ARRIVED or str(booking["booking_id"]) in self.arrived_at
            arrival = booking.get("arrival")
            soon = arrival is not None and 0 <= arrival - now <= 90
            if not waiting and not soon and str(booking["booking_id"]) not in self.early:
                continue
            if booking.get("room"):
                room = self._room_map().get(int(booking["room"]))
                if room and room.get("clean") and room_allowed(room, self.policy) and booking["prefs"].hard_ok(room):
                    continue
            clean_choice, _ = choose_room(booking, self.rooms, rows, self.policy, now)
            if clean_choice:
                continue
            for room in self.rooms:
                if room.get("clean") or occupied(room.get("occupied_by")):
                    continue
                if room_allowed(room, self.policy) and booking["prefs"].hard_ok(room):
                    needed.add(int(room["room"]))
        return needed

    def _dispatch_clean(self) -> None:
        now = self.now()
        busy = {int(room["room"]) for room in self.rooms if room.get("cleaner_inside")} | set(self.clean_inflight)
        capacity = int(self.policy.get("max_cleaners") if self.policy.get("max_cleaners") is not None else 2)
        free = capacity - len(busy)
        if free <= 0:
            return
        needed = self._needed_dirty_rooms(now)
        order = [room for room in rank_dirty(self.rooms, self.dirty_since, now, needed, self.policy) if room not in busy]
        for room in order[:free]:
            payload = self.api.post("/clean", {"room": room})
            if payload.get("ok") is False:
                self.log(f"Could not clean room {room}: {payload.get('error')}")
                continue
            self.clean_inflight.add(room)
            self.log(f"Cleaner sent to room {room}.")


def main() -> None:
    load_dotenv(ROOT / ".env")
    key = os.environ.get("HOTEL_API_KEY", "").strip()
    base = os.environ.get("HOTEL_API_BASE", BASE_DEFAULT).strip() or BASE_DEFAULT
    if not key or key == "paste-your-key-here":
        raise SystemExit("Put your hotel key in .env as HOTEL_API_KEY, then run python3 bot.py again.")
    api = HotelAPI(base, key)
    engine = Engine(api)
    engine.log(f"Connected. Event cursor is {engine.after}.")
    while True:
        try:
            if not engine.tick():
                break
        except KeyboardInterrupt:
            engine.log("Stopped by hand. State was saved.")
            engine.save()
            break
        except SystemExit:
            engine.save()
            raise
        except Exception as exc:
            engine.log(f"Loop error, continuing: {exc}")
            engine.save()
            time.sleep(1)
        time.sleep(0.25)


if __name__ == "__main__":
    main()
