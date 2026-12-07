# Azzurro hotel runner

This program runs one hotel day. Guests book, arrive, leave, and write in. The program reads the hotel API and decides the room, the cleaning, the repair, and the reply.

The hotel day on the clock is 06:00 to 22:00. A practice day takes about 12 real minutes. The final day takes about 60 real minutes. Start the day on the task page first, then start this program.

## Run it

Python 3.10 or newer. No packages to install.

```bash
cp .env.example .env
```

Open `.env` and paste the key from the task page into `HOTEL_API_KEY`.

```bash
python3 bot.py
```

Leave that window open until the log says the day has finished. A restart is safe: `state.json` remembers the event cursor, replies, repairs, and the notice.

Check the rules without a key:

```bash
python3 test_bot.py
```

## What it decides

**Rooms (30).** When a guest arrives, it gives them the smallest free, clean room that fits. A single can go into a double or a family room. A family room never goes to someone who booked a smaller type the other way: nobody is given a smaller room than they booked. Guests marked `step_free`, and comments about stairs, a wheelchair, or the ground floor, stay on floor 1. Someone who already has a fitting room stays there.

**Comments (15).** A comment is read before the room is chosen. "High floor" and "quiet" prefer the top floors and the end rooms. "Next to room 204" prefers the neighbouring door. A hard request, such as "I cannot do stairs", is followed even if that means waiting for the right room to be cleaned. A soft request does not cause a move after the guest is already in a fitting room.

**Cleaning (10).** A room becomes dirty when the guest leaves. Two cleaners, 30 hotel minutes each, and a room is cleaned within 4 hours. Occupied rooms and rooms with a cleaner already inside are skipped. A dirty room that an arriving guest needs jumps the queue, then the oldest dirt.

**Messages and repairs (20).** Every message gets one reply. Topics are only the ones that apply: `room_problem`, `noise`, `late_arrival`, `early_checkin`, `refund`, `lost_property`, `safety`, `question`. `escalate` is true only when the guest wants money back or someone could get hurt. The reply never promises money. A manager is the only person who can agree to that. A broken fitting is given to the one repair person, who takes 45 hotel minutes. The guest is not moved unless they ask, the room is dirty or unsafe, or the notice says to move them.

**The notice (25).** Around the middle of the day the API sends a plain-English notice with a deadline. The program reads it sentence by sentence. A closed floor or a burst pipe is blocked, guests in those rooms are moved to a clean suitable room, and a sick cleaner drops the hotel to one cleaner. It does not move anyone the notice does not require. The raw notice is printed in the log.

If a notice is unusual, copy `control.json.example` to `control.json` and edit it while the day is running. The program reloads that file on the next loop. Example: block room 304 and move the guest out.

```json
{
  "block_rooms": [304],
  "vacate_rooms": [304],
  "unsafe_rooms": [304],
  "max_cleaners": 2
}
```

An optional `OPENAI_API_KEY` sends the same notice to a model as a second reading. The program already acts on its own reading if that key is empty or the call fails.

## How to say this on camera

The program is one loop. It polls `/events`, `/rooms`, `/bookings`, and `/status`, and every response carries `hotel_time`.

When someone arrives I keep the room they have if it is free, clean, big enough, and allowed by their comment. Otherwise I pick the smallest clean room that fits. Step-free guests only get floor 1. I do not move a guest who is already in a suitable room.

Two cleaners work the dirty empty rooms, with arrivals and the 4-hour limit first. One repair person handles broken fittings. Messages are answered as they come in. Refunds and anyone who could get hurt are escalated, and I never promise money back.

The notice is the 25-point part. I block the rooms or floors it names, move only the guests who have to move, and finish before the deadline printed in the notice. If the wording is odd I can edit `control.json` or call the API by hand without stopping the day.

## API

Base: `https://ai-interview.azzurrohotels.com:3007/api/hotel/v1`

Header: `Authorization: Bearer YOUR_KEY`

At most 5 requests a second. This program stays near 4. The bookings report can be an hour behind, so events win when they disagree.

Remove the key from the code before you put the repo on GitHub. `.env` and `state.json` are gitignored.
