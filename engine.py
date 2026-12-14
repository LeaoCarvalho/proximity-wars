"""Authoritative match rules for Proximity Wars.

`Match` knows nothing about networking. `start()` and `handle()` return an
outbox: a list of (player_index, message) pairs for the server to send.
Every successful action sends each player a full "state" snapshot of what
that player is allowed to see, plus a list of event lines for the log.
"""

import copy
import random
from dataclasses import dataclass, field

from rules import BOARD_W, EFFECTS, PLAYER_KEYS, REGION_SIZE, deals_damage, effects_to_text, region_tiles

# Statuses that last a number of the affected player's turns and count down at the END of them.
DURATION = ("stun", "confuse", "silence", "haste", "vision")
# Statuses that act at the START of the affected player's turn.
STACKING = ("poison", "delayed_heal")   # several can run at once; others replace the old one


@dataclass
class CurePoint:
    tile: int          # 0-based
    value: int
    active: bool = True
    timer: int | None = None   # own turns until it is back; None = not counting


@dataclass
class CureSet:
    points: list
    cooldown: int | None       # None = never recharges
    recharge: str              # "each" or "all_used"
    respawn: str               # "same" or "random"
    options: list              # 0-based tiles a point can respawn on
    group_timer: int | None = None   # used by "all_used"


@dataclass
class Player:
    pos: int
    hp: int
    cures: CureSet
    hand: list = field(default_factory=list)
    cures_this_turn: int = 0
    discards: int = 0          # roguelike: discards since the last offer
    pending_offers: int = 0    # roguelike: offers earned but not yet shown
    offer: list | None = None  # roguelike: cards to choose from right now
    statuses: list = field(default_factory=list)   # [{"type", "turns"/"amount"/"dir", "fresh"}]

    def has(self, kind):
        return any(s["type"] == kind for s in self.statuses)


def build_cures(cfg, player_index, rng):
    """Translate any cure mode into the general CureSet model."""
    c = cfg["cure"]
    key = PLAYER_KEYS[player_index]
    mode = c["mode"]
    if mode == "A":
        points = [CurePoint(t - 1, c["value"]) for t in c["points"][key]]
        return CureSet(points, c["cooldown"], "all_used", "same", [])
    if mode == "B":
        first = player_index * REGION_SIZE
        points = [CurePoint(first + i, v) for i, v in enumerate(c["values"][key]) if v > 0]
        return CureSet(points, None, "each", "same", [])
    if mode == "C":
        options = [t - 1 for t in c["options"][key]]
        points = [CurePoint(rng.choice(options), c["value"])] if options else []
        return CureSet(points, c["cooldown"], "each", "random", options)
    points = [CurePoint(p["tile"] - 1, p["value"]) for p in c["points"][key]]
    options = [t - 1 for t in c["options"][key]]
    return CureSet(points, c["cooldown"], c["recharge"], c["respawn"], options)


class Match:
    def __init__(self, cfg, rng=None):
        self.cfg = cfg
        self.rng = rng or random.Random()
        self.max_hp = cfg["max_hp"]
        self.mode = cfg["attack_mode"]
        self.bank = cfg["attacks"]
        self.turn = 0
        self.game_over = False
        self.winner = None
        self.wait_card = None
        self.notes = [[], []]   # event lines from turn starts (burn, poison...), sent with the next states
        self.casts = [[], []]   # cards each player may see cast (for the client's card log)

        self.players = []
        for i, key in enumerate(PLAYER_KEYS):
            start = cfg["start"][key]
            if start == "random":
                pos = self.rng.choice([t - 1 for t in region_tiles(i)])
            else:
                pos = start - 1
            self.players.append(Player(pos=pos, hp=self.max_hp, cures=build_cures(cfg, i, self.rng)))

        self._deal()

    # ------------------------------------------------------------------
    # Cards
    # ------------------------------------------------------------------
    def _card(self, card):
        return copy.deepcopy(card)

    def _deal(self):
        kind = self.mode["type"]
        if kind == "default":
            for p in self.players:
                p.hand = [self._card(c) for c in self.bank]
        elif kind == "2-2-1":
            h = self.mode["hand_size"]
            drawn = [self._card(c) for c in self._draw_221(2 * h + 1)]
            self.players[0].hand = drawn[:h]
            self.players[1].hand = drawn[h:2 * h]
            self.wait_card = drawn[2 * h]
        else:
            for p in self.players:
                p.hand = [self._card(self.rng.choice(self.bank)) for _ in range(self.mode["initial_cards"])]

    def _draw_221(self, count):
        """`count` different bank cards, at most max_no_damage of them dealing no damage
        (otherwise a 2-2-1 match, which never gets new cards, might never end)."""
        limit = self.mode.get("max_no_damage")
        order = self.rng.sample(self.bank, len(self.bank))
        if limit is None:
            return order[:count]
        drawn, harmless = [], 0
        for card in order:
            if not deals_damage(card):
                if harmless >= limit:
                    continue
                harmless += 1
            drawn.append(card)
            if len(drawn) == count:
                break
        self.rng.shuffle(drawn)   # so the harmless cards are not always dealt first
        return drawn

    def _make_offer(self, p):
        k = self.mode["choices"]
        if len(self.bank) >= k:
            cards = self.rng.sample(self.bank, k)
        else:
            cards = [self.rng.choice(self.bank) for _ in range(k)]
        p.offer = [self._card(c) for c in cards]
        p.pending_offers -= 1

    # ------------------------------------------------------------------
    # Cures
    # ------------------------------------------------------------------
    def _reactivate(self, cs, point):
        point.active = True
        point.timer = None
        if cs.respawn == "random" and cs.options:
            taken = {q.tile for q in cs.points if q.active and q is not point}
            free = [t for t in cs.options if t not in taken] or cs.options
            point.tile = self.rng.choice(free)

    def _use_cure(self, cs, point):
        point.active = False
        if cs.recharge == "each":
            if cs.cooldown is None:
                return
            if cs.cooldown == 0:
                self._reactivate(cs, point)
            else:
                point.timer = cs.cooldown
        else:
            if any(q.active for q in cs.points) or cs.cooldown is None:
                return
            if cs.cooldown == 0:
                for q in cs.points:
                    self._reactivate(cs, q)
            else:
                cs.group_timer = cs.cooldown

    def _tick_cures(self, cs):
        """Called at the start of the owner's turn."""
        if cs.recharge == "each":
            for q in cs.points:
                if not q.active and q.timer is not None:
                    q.timer -= 1
                    if q.timer <= 0:
                        self._reactivate(cs, q)
        elif cs.group_timer is not None:
            cs.group_timer -= 1
            if cs.group_timer <= 0:
                cs.group_timer = None
                for q in cs.points:
                    self._reactivate(cs, q)

    # ------------------------------------------------------------------
    # Turn flow
    # ------------------------------------------------------------------
    def _begin_turn(self, index):
        p = self.players[index]
        p.cures_this_turn = 0
        self._tick_cures(p.cures)
        self._start_statuses(index)
        if self.game_over:
            return
        if not self._can_move(p) and not self._can_attack(p):
            self._note(index, "You can't move or cast: turn skipped.", "Opponent can't move or cast: turn skipped.")
            self._end_turn()

    def _end_turn(self):
        self._finish_statuses(self.turn)
        self.turn = 1 - self.turn
        self._begin_turn(self.turn)

    # ------------------------------------------------------------------
    # Statuses
    # ------------------------------------------------------------------
    def _note(self, index, mine, theirs=None):
        self.notes[index].append(mine)
        if theirs:
            self.notes[1 - index].append(theirs)

    def _region(self, index):
        lo = index * REGION_SIZE
        return lo, lo + REGION_SIZE - 1

    def _start_statuses(self, index):
        p = self.players[index]
        lo, hi = self._region(index)
        keep = []
        for s in p.statuses:
            kind = s["type"]
            if kind == "burn":
                self._hurt(index, s["amount"], "You burn", "Opponent burns")
                s["amount"] -= 1
                if s["amount"] > 0:
                    keep.append(s)
            elif kind in ("poison", "delayed_heal"):
                s["turns"] -= 1
                if s["turns"] > 0:
                    keep.append(s)
                elif kind == "poison":
                    self._hurt(index, s["amount"], "The poison hits you", "The poison hits the opponent")
                else:
                    gained = min(self.max_hp, p.hp + s["amount"]) - p.hp
                    p.hp += gained
                    self._note(index, f"You heal +{gained} HP.", f"Opponent heals +{gained} HP.")
            elif kind in ("pull", "push"):
                new = max(lo, min(hi, p.pos + s["dir"]))
                if new != p.pos:
                    p.pos = new
                    self._note(index, f"You are {'pulled' if kind == 'pull' else 'pushed'} to tile {new + 1}.",
                               f"Opponent is {'pulled' if kind == 'pull' else 'pushed'}.")
                s["turns"] -= 1
                if s["turns"] > 0:
                    keep.append(s)
            elif kind == "abduct":
                p.pos = self.rng.randint(lo, hi)
                self._note(index, f"You were abducted to tile {p.pos + 1}!", "Opponent was abducted.")
            else:
                keep.append(s)
            if self.game_over:
                return
        p.statuses = keep

    def _finish_statuses(self, index):
        p = self.players[index]
        keep = []
        for s in p.statuses:
            if s["type"] in DURATION:
                if s.pop("fresh", False):      # applied during this same turn: starts counting next turn
                    keep.append(s)
                    continue
                s["turns"] -= 1
                if s["turns"] <= 0:
                    continue
            keep.append(s)
        p.statuses = keep

    def _hurt(self, index, amount, mine, theirs):
        p = self.players[index]
        p.hp = max(0, p.hp - amount)
        self._note(index, f"{mine}: -{amount} HP.", f"{theirs}: -{amount} HP.")
        if p.hp <= 0 and not self.game_over:
            self.game_over = True
            self.winner = 1 - index
            self._note(index, "You lose.", "You win!")

    def _apply_effects(self, caster, card, hit):
        """Effects on the enemy need a hit; effects on yourself always happen. Returns event lines."""
        mine, theirs = [], []
        enemy = 1 - caster
        for e in card.get("effects", []):
            kind, target = e["type"], e.get("target", EFFECTS[e["type"]][1])
            label = EFFECTS[kind][3]
            if kind == "swap_hands":
                a, b = self.players
                a.hand, b.hand = b.hand, a.hand
                mine.append("You swapped hands with the opponent!")
                theirs.append("The opponent swapped hands with you!")
                continue
            if target == "enemy" and not hit:
                continue
            who = enemy if target == "enemy" else caster
            p = self.players[who]
            if kind == "push":   # all at once, stopping at the edge of their side
                lo, hi = self._region(who)
                away = 1 if p.pos > self.players[caster].pos else -1
                new = max(lo, min(hi, p.pos + away * e["tiles"]))
                moved = abs(new - p.pos)
                p.pos = new
                if moved:
                    mine.append(f"Opponent pushed back {moved} tile{'s' if moved != 1 else ''}.")
                    theirs.append(f"You are pushed back to tile {new + 1}.")
                else:
                    mine.append("Opponent can't be pushed further.")
                    theirs.append("You are pushed against the edge.")
                continue
            if kind == "heal":
                gained = min(self.max_hp, p.hp + e["amount"]) - p.hp
                p.hp += gained
                if who == caster:
                    mine.append(f"You heal +{gained} HP.")
                    theirs.append(f"Opponent heals +{gained} HP.")
                else:
                    mine.append(f"Opponent heals +{gained} HP.")
                    theirs.append(f"You heal +{gained} HP.")
                continue
            status = {"type": kind}
            for key in ("turns", "amount"):
                if key in e:
                    status[key] = e[key]
            if kind in ("pull", "push"):
                toward = 1 if self.players[caster].pos > p.pos else -1
                status["dir"] = toward if kind == "pull" else -toward
            if kind in DURATION and who == self.turn:
                status["fresh"] = True
            if kind not in STACKING:
                p.statuses = [s for s in p.statuses if s["type"] != kind]
            p.statuses.append(status)
            detail = _status_text(status)
            if who == enemy:
                mine.append(f"Opponent: {detail}.")
                theirs.append(f"You: {detail}.")
            else:
                mine.append(f"You: {detail}.")
                theirs.append(f"Opponent: {detail}.")
        return mine, theirs

    def _can_move(self, p):
        return not p.has("stun")

    def _can_attack(self, p):
        return not p.has("silence") and bool(p.hand or p.offer)

    def start(self):
        self._begin_turn(self.turn)
        return self._states(["Match started. Player 1 moves first."], ["Match started. Player 1 moves first."])

    def handle(self, player, msg):
        if self.game_over:
            return self._error(player, "The match is over.")
        action = msg.get("action")
        if action == "pick":
            return self._pick(player, msg)
        if player != self.turn:
            return self._error(player, "It is not your turn.")
        if action == "move":
            return self._move(player, msg)
        if action == "heal":
            return self._heal(player)
        if action == "attack":
            return self._attack(player, msg)
        return self._error(player, "Unknown action.")

    def _move(self, player, msg):
        direction = msg.get("direction")
        if direction not in (-1, 1):
            return self._error(player, "Invalid move.")
        p = self.players[player]
        if not self._can_move(p):
            return self._error(player, "You can't move this turn (Stop!).")
        if p.pos + direction + 1 not in region_tiles(player):
            return self._error(player, "You cannot leave your region.")
        mine = []
        if p.has("confuse") and self.rng.random() < 0.5:
            direction = -direction
            mine.append("You are confused and stumble the other way!")
        lo, hi = self._region(player)
        steps = 2 if p.has("haste") else 1
        new_pos = p.pos
        for _ in range(steps):
            if lo <= new_pos + direction <= hi:
                new_pos += direction
        if new_pos == p.pos:
            mine.append("You couldn't move.")
        else:
            mine.append(f"You moved to tile {new_pos + 1}.")
        p.pos = new_pos
        self._end_turn()
        return self._states_for(player, mine, ["Opponent moved."])

    def _heal(self, player):
        p = self.players[player]
        if p.cures_this_turn >= self.cfg["cures_per_turn"]:
            limit = self.cfg["cures_per_turn"]
            return self._error(player, f"You can only cure {limit} time(s) per turn.")
        point = next((q for q in p.cures.points if q.active and q.tile == p.pos), None)
        if point is None:
            return self._error(player, "There is no active cure on your tile.")
        gained = min(self.max_hp, p.hp + point.value) - p.hp
        p.hp += gained
        p.cures_this_turn += 1
        self._use_cure(p.cures, point)
        mine = [f"You cured +{gained} HP."]
        theirs = [f"Opponent cured +{gained} HP."]
        if self.cfg["cure_ends_turn"]:
            self._end_turn()
        return self._states_for(player, mine, theirs)

    def _attack(self, player, msg):
        p = self.players[player]
        if not p.hand:
            if p.offer is not None:
                return self._error(player, "Pick a new card first.")
            return self._error(player, "You have no cards left.")
        if p.has("silence"):
            return self._error(player, "You can't cast this turn (disenchanted).")
        card_index = msg.get("card")
        if not isinstance(card_index, int) or isinstance(card_index, bool) or not 0 <= card_index < len(p.hand):
            return self._error(player, "Invalid card.")

        card = p.hand[card_index]
        other = 1 - player
        enemy = self.players[other]
        distance = abs(p.pos - enemy.pos)
        hit = distance in card["tiles"]
        damage = card["damage"] if hit else 0
        enemy.hp = max(0, enemy.hp - damage)

        kind = self.mode["type"]
        extra = []
        if kind == "2-2-1":
            p.hand[card_index], self.wait_card = self.wait_card, card
            extra.append(f"You drew {p.hand[card_index]['name']}.")
        elif kind == "roguelike":
            p.hand.pop(card_index)
            p.discards += 1
            while p.discards >= self.mode["discards_per_pick"]:
                p.discards -= self.mode["discards_per_pick"]
                p.pending_offers += 1
            if p.offer is None and p.pending_offers > 0:
                self._make_offer(p)
                extra.append("Choose a new card.")

        name = card["name"]
        aims = card["damage"] > 0 or any(e.get("target", EFFECTS[e["type"]][1]) == "enemy"
                                         for e in card.get("effects", []))
        if not aims:
            mine = [f"You cast {name}."]
            theirs = [f"Opponent cast {name}."]
        elif hit and damage:
            mine = [f"{name}: HIT for {damage} damage."]
            theirs = [f"Opponent's {name} hit you for {damage} damage."]
        elif hit:
            mine = [f"{name}: HIT."]
            theirs = [f"Opponent's {name} hit you."]
        else:
            mine = [f"{name}: MISS."]
            theirs = [f"Opponent's {name} missed."]
        # The opponent only learns which card it was if it affected them (a hit) or the caster
        # (an effect on themselves, or Switch!). A plain miss stays anonymous.
        on_self = any(e.get("target", EFFECTS[e["type"]][1]) in ("self", "both") for e in card.get("effects", []))
        known = (hit and aims) or on_self or not aims
        if not known:
            theirs = ["Opponent's attack missed."]
        cast = {"by": player, "name": name, "damage": card["damage"], "tiles": list(card["tiles"]),
                "tier": card.get("tier"), "hit": hit if aims else None, "effects": effects_to_text(card.get("effects"))}
        self.casts[player].append(cast)
        if known:
            self.casts[other].append(dict(cast))
        fx_mine, fx_theirs = self._apply_effects(player, card, hit)
        mine += fx_mine
        theirs += fx_theirs

        if enemy.hp <= 0:
            self.game_over = True
            self.winner = player
            mine.append("You win!")
            theirs.append("You lose.")
        else:
            self._end_turn()
        return self._states_for(player, mine + extra, theirs)

    def _pick(self, player, msg):
        p = self.players[player]
        if p.offer is None:
            return self._error(player, "There is no card to pick.")
        index = msg.get("index")
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(p.offer):
            return self._error(player, "Invalid choice.")
        card = p.offer[index]
        p.hand.append(card)
        p.offer = None
        events = [f"You picked {card['name']}."]
        if p.pending_offers > 0:
            self._make_offer(p)
            events.append("Choose another card.")
        return self._states_for(player, events, [])

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------
    def view(self, index):
        p = self.players[index]
        enemy = self.players[1 - index]
        cs = p.cures
        view = {
            "type": "state",
            "player": index,
            "turn": self.turn,
            "your_turn": self.turn == index and not self.game_over,
            "your_pos": p.pos,
            "your_hp": p.hp,
            "opponent_hp": enemy.hp,
            "max_hp": self.max_hp,
            "hand": copy.deepcopy(p.hand),
            "opponent_hand_size": len(enemy.hand),
            "attack_mode": self.mode["type"],
            "cures": [
                {"tile": q.tile, "value": q.value, "active": q.active, "timer": q.timer}
                for q in cs.points
            ],
            "cure_respawn": cs.respawn,
            "cure_recharge": cs.recharge,
            "cure_group_timer": cs.group_timer,
            "cures_left_this_turn": self.cfg["cures_per_turn"] - p.cures_this_turn,
            "cure_ends_turn": self.cfg["cure_ends_turn"],
            # statuses of Player 1 and Player 2 (both players see both)
            "statuses": [[{k: v for k, v in s.items() if k != "fresh"} for s in q.statuses] for q in self.players],
            "can_move": self._can_move(p),
            "can_attack": self._can_attack(p),
            "game_over": self.game_over,
            "winner": self.winner,
        }
        if p.has("vision"):
            view["opponent_pos"] = enemy.pos
        if self.mode["type"] == "2-2-1":
            view["wait_card"] = copy.deepcopy(self.wait_card)
        if self.mode["type"] == "roguelike":
            view["offer"] = copy.deepcopy(p.offer)
            view["offers_pending"] = p.pending_offers
            view["discards_until_pick"] = self.mode["discards_per_pick"] - p.discards
        return view

    def _states(self, events0, events1):
        out = []
        for i, events in enumerate((events0, events1)):
            state = self.view(i)
            state["events"] = list(events) + self.notes[i]
            state["casts"] = self.casts[i]
            out.append((i, state))
        self.notes = [[], []]
        self.casts = [[], []]
        return out

    def _states_for(self, actor, mine, theirs):
        if actor == 0:
            return self._states(mine, theirs)
        return self._states(theirs, mine)

    def _error(self, player, message):
        return [(player, {"type": "error", "message": message})]


def _status_text(s):
    """Human text for a status, e.g. "Poisoned (25 dmg in 6 turns)"."""
    kind = s["type"]
    label = EFFECTS[kind][3]
    if kind == "burn":
        return f"{label} ({s['amount']})"
    if kind == "poison":
        return f"{label} ({s['amount']} dmg in {s['turns']})"
    if kind == "delayed_heal":
        return f"{label} (+{s['amount']} in {s['turns']})"
    if "turns" in s:
        return f"{label} ({s['turns']} turn{'s' if s['turns'] != 1 else ''})"
    return label


__all__ = ["Match", "BOARD_W", "status_text"]
status_text = _status_text
