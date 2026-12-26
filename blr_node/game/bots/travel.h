// What a bot does without an enemy in sight: chase, follow the noise, or cross the map to a far place.

// The game's bots know only spawn points as destinations. Take places all over the navmesh instead.
void Match::survey(Obj p) {
    struct { Vec at, extent; Array<Vec> out; } args = {p->pos(), {30000,30000,8000}, {nullptr,0,0}};
    api.call(api.nav, Floor, &args);
    int total = args.out.count(100000);
    constexpr int Most = sizeof(places) / sizeof(*places);
    for (float gap = 700; total && gap < 4000; gap *= 1.25f) {
        placeCount = 0;
        int k = static_cast<int>(random(0, static_cast<float>(total)));
        bool full = false;
        for (int i = 0; i < total && !full; ++i, k = (k + 7919) % total) {
            Vec at = args.out.data[k];
            bool apart = true;
            for (int j = 0; j < placeCount && apart; ++j) apart = (places[j].at - at).size2() > gap*gap;
            if (!apart) continue;
            full = placeCount == Most;
            if (!full) places[placeCount++] = {at, {-1000,-1000}, 0, 0};
        }
        if (!full) break;
    }
    if (args.out.data) freeArray(args.out.data);
    middle = {};
    for (int i = 0; i < placeCount; ++i) middle = middle + places[i].at * (1.f / placeCount);
    note(NoteRound, nullptr, round, p->pos(), static_cast<float>(total), 0, placeCount);
}

// Far enough to show intent, onward rather than back, where the team has not been, and in the region of an enemy.
// The enemy's position picks a region of the map, never a spot.
int Match::choosePlace(Bot& b, Obj p) {
    Vec at = p->pos(), ahead = p->at<Vec>(0x134);
    float speed = root(ahead.xy());
    ahead = speed > 100 ? ahead * (1 / speed) : facing(p->num(0x64));
    Vec foes[16];
    int foeCount = 0;
    Obj c = b.controller.get(), other = world->ptr(0x460);
    for (int i = 0; other && i < 512 && foeCount < 16; ++i, other = other->ptr(0x1d8))
        if (enemy(c, other->ptr(0x1cc))) foes[foeCount++] = other->ptr(0x1cc)->pos();
    int team = b.team == 1 ? 1 : 0, best = -1;
    float top = -1.e9f;
    for (int i = 0; i < placeCount; ++i) {
        Place& q = places[i];
        if (now < q.closed || i == b.place) continue;
        Vec d = q.at - at;
        float distance = root(d.xy());
        if (distance < 1200) continue;
        float s = random(0, 1.5f) - q.fails;
        s += clamp(distance / 3500, 0, 1.2f) - clamp((distance - 8000) / 4000, 0, 1);
        s += (d.x*ahead.x + d.y*ahead.y) / distance;
        s += clamp((now - q.used[team]) / 60, 0, 1);
        for (int past : b.past) if (past == i) s -= 1.5f;
        float nearest = 1.e30f;
        for (int j = 0; j < foeCount; ++j) {
            float e = (foes[j] - q.at).size2();
            if (e < nearest) nearest = e;
        }
        if (nearest < 2800.f*2800.f) s += 1.3f;
        for (auto& mate : bots)
            if (&mate != &b && mate.controller.address && mate.team == b.team && mate.plan == Roam &&
                (mate.goal - q.at).xy() < 1500*1500) s -= .6f;
        if (s > top) { top = s; best = i; }
    }
    return best;
}

void Match::walk(Bot& b, Obj c, Obj p, int plan, Vec to, float extra) {
    b.plan = plan;
    b.goal = to;
    b.planSince = now;
    b.pathFailed = false;
    float distance = root((to - p->pos()).size2());
    b.planUntil = now + distance / 585 * 2 + 4;
    stance(b, p, false);
    order(b, c, to);
    if (b.sprinting) api.flag(c, Running, true); // the go-to command starts at a walk
    ++stats.goals;
    note(NoteGoal, c, plan, to, distance, extra, b.place);
}

// The whole sprint is the pawn's own: it costs stamina, plays the animation and keeps the gun down.
void Match::sprint(Bot& b, Obj c, Obj p, bool run) {
    if (b.sprinting == run) return;
    api.flag(c, Running, run);
    api.flag(p, Sprint, run);
    b.sprinting = run;
    b.sprintSince = now;
    if (run) ++stats.sprints;
    note(NoteSprint, c, run, p->pos(), p->value(0x660));
}

// Every frame. Takes the route from the game's path search and walks it. The game's own follower brakes to a speed of 200
// in front of every point, and several times a minute it fails to tell the next one: then it forgets the path and walks
// straight at the goal, into whatever wall is in between.
void Match::stride(Bot& b, Obj c, Obj p) {
    Byte& state = c->at<Byte>(0x47d);
    Vec& to = c->at<Vec>(0x444);
    Vec& last = c->at<Vec>(0x454);
    Vec at = p->pos();
    if (now < b.restUntil || b.toss == 2) {
        to = last = at;
        state = 0;
        p->at<Vec>(0x140) = {};
        b.routeSize = 0;
        b.rested = true;
        return;
    }
    if (b.rested) {
        b.rested = false;
        if (ordered(b, c)) order(b, c, b.sentTo); // the order still runs, but the rest took its destination
    }
    // The game brakes while it searches the path to a new place. Keep the speed until the route is there.
    if (now < b.glideUntil) {
        if (p->at<Byte>(0x94) != 1 || (b.routeSize && (b.routeGoal - b.sentTo).size2() < 4)) b.glideUntil = 0;
        else {
            p->at<Vec>(0x134).x = b.glide.x;
            p->at<Vec>(0x134).y = b.glide.y;
        }
    }
    // 1.40 raises no event when it finds no path. It goes from "find path" to "walk straight at the goal".
    if (b.moveState == 5 && state == 2 && (to - at).xy() > 250*250) {
        b.pathFailed = true;
        ++b.failures;
        ++stats.noPath;
    } else if (b.moveState == 5 && state == 6) {
        b.failures = 0;
        if (on(Stride)) takeRoute(b, c, to);
    }
    Byte before = b.moveState;
    b.moveState = state;
    if (p->at<Byte>(0x94) == 2 && now < b.hopUntil) {
        // Hold forward during the hop, as a player does.
        Vec& speed = p->at<Vec>(0x134);
        speed.x = b.hopWay.x * 400;
        speed.y = b.hopWay.y * 400;
    }
    if (p->at<Byte>(0x94) != 1 || p->at<Byte>(0x651)) return; // only on its feet, not in a special move
    Obj doing = c->ptr(0x3dc);
    if (doing && doing->type("FoxAIAction_FightStationary")) b.routeSize = 0; // it stands still on purpose
    if (b.routeSize) {
        if ((to - b.routeTo).size2() > 1 && (to - b.routeGoal).size2() > 1) b.routeSize = 0; // sent elsewhere
        else {
            float pass = b.bought ? 62.f : 38.f; // a point that the game reaches first stops the bot, and a bought one runs
            while (b.routeAt < b.routeSize) {
                Vec gap = b.route[b.routeAt] - at;
                if (gap.xy() > pass*pass || gap.z > 60) break; // far below is a ledge: walk on and drop
                ++b.routeAt;
            }
            if (b.routeAt == b.routeSize) {
                // The end, or the end of the part that fits here. Search from here for the rest.
                b.routeSize = 0;
                to = b.routeGoal;
                if ((to - at).xy() > 120*120) last = {};
                else last = to; // there: the game brakes and ends the walk
                return;
            }
            to = last = b.routeTo = b.route[b.routeAt];
            if (state != 3) state = 2;
            // Look where the route goes, not at the next corner stone.
            int k = b.routeAt;
            while (k + 1 < b.routeSize && (b.route[k] - at).xy() < 350*350) ++k;
            c->at<Vec>(0x460) = {b.route[k].x, b.route[k].y, at.z};
            bool end = b.routeAt + 1 == b.routeSize && (b.routeGoal - at).xy() < 250*250 && b.plan != Roam;
            if (!end) p->value(0x228) = p->value(0x22c);
            b.moveState = 7;
            if (b.routeAt != b.legAt) {
                b.legAt = b.routeAt;
                b.legUntil = now + root((b.route[b.routeAt] - at).xy()) / 250 + 2.5f;
            }
            if (now > b.legUntil) {
                // It cannot get onto this point, which may lie too high.
                b.legAt = -1;
                if (squeeze(b, c, p)) return;
                b.routeSize = 0;
                b.pathFailed = true;
                ++b.failures;
                return;
            }
            wedged(b, c, p);
        }
        return;
    }
    if ((before == 6 || before == 7) && state == 2 && (to - at).xy() > 250*250) {
        last = {}; // the game lost the path: a cleared LastDestination starts a new search
        ++stats.broken;
    }
}

// Remembers the spots that stop bots. Returns how often this one did in this match.
Match::Snag& Match::snagged(Vec at) {
    Snag* slot = &snags[0];
    for (auto& s : snags) {
        if (s.hits && (s.at - at).size2() < 110*110) { ++s.hits; return s; }
        if (s.hits < slot->hits) slot = &s;
    }
    slot->at = at;
    slot->hits = 1;
    slot->vain = 0;
    return *slot;
}

// Past a known snag, to the next point of the route. Never in sight of a player.
bool Match::squeeze(Bot& b, Obj c, Obj p) {
    Vec at = p->pos();
    for (auto& h : humans) {
        Obj other = h.controller.get(), eye = other ? other->ptr(0x1cc) : nullptr;
        if (alive(eye) && (eye->pos() - at).size2() < 5000.f*5000.f && api.clear(eye, eyes(eye->pos()), eyes(at), false)) return false;
    }
    for (int i = b.routeAt; i < b.routeSize; ++i) {
        float d = (b.route[i] - at).xy();
        if (d < 90*90) continue;
        if (d > 450*450) return false;
        struct { Vec at; int ok; } args = {{b.route[i].x, b.route[i].y, b.route[i].z + 100}, 0};
        api.call(p, SetLocation, &args);
        if (!args.ok) continue;
        b.routeAt = i;
        b.wedges = 0;
        ++stats.placed;
        note(NotePlaced, c, 1, args.at, root(d));
        return true;
    }
    return false;
}

// Jumps over a low edge or a barrier in the way, if there is room above it. sure skips the search for the edge.
bool Match::hop(Bot& b, Obj c, Obj p, Vec to, bool sure) {
    Vec at = p->pos(), line = to - at;
    float length = root(line.xy());
    if (length < 1) return false;
    line = Vec{line.x, line.y, 0} * (90 / length);
    Vec low = {at.x, at.y, at.z - 50}, high = {at.x, at.y, at.z + 50};
    if ((!sure && api.clear(p, low, low + line, false, 30)) || !api.clear(p, high, high + line, false, 26)) return false;
    struct { int updating, ok; } args = {};
    api.send(p, Jump, &args);
    if (!args.ok) return false;
    b.hopUntil = now + .7f;
    b.hopWay = line * (1 / 90.f);
    note(NoteJump, c, 0, at);
    return true;
}

// A corner of a wall or a prop stops the bot. Step around it at once, then hop, long before recover() would act.
void Match::wedged(Bot& b, Obj c, Obj p) {
    Vec at = p->pos(), ahead = b.route[b.routeAt] - at, speed = p->at<Vec>(0x134);
    float gap = root(ahead.xy());
    // Speed towards the next point: a bot that slides along a wall moves too.
    if (gap < 50 || speed.x * ahead.x + speed.y * ahead.y > 70 * gap) {
        b.wedgeSince = now;
        if ((at - b.wedgeAt).xy() > 120*120) b.wedges = 0;
        return;
    }
    if (now - b.wedgeSince < .45f || b.wedges > 4) return;
    b.wedgeSince = now;
    b.wedgeAt = at;
    Snag& snag = snagged(at);
    if (now - b.hopUntil < 1.5f) ++snag.vain; // it hopped a moment ago and is still here
    if (snag.hits >= 3 && squeeze(b, c, p)) return;
    ++b.wedges;
    Vec to = b.route[b.routeAt], line = to - at;
    if (snag.vain < 2 && hop(b, c, p, to, !(b.wedges & 1))) return; // a thin edge can escape the search: the second time, just try
    float length = root(line.xy());
    if (length < 1) return;
    line = Vec{line.x, line.y, 0} * (1 / length);
    constexpr float wide[] = {60, 95, 130, 210, 320, 60, 95, 130};
    for (int i = 0; i < 16; ++i) {
        float offset = (i & 1 ? -1.f : 1.f) * wide[i / 2];
        Vec spot = at + Vec{-line.y * offset - line.x * 35, line.x * offset - line.y * 35, 0};
        if (!api.clear(p, {at.x, at.y, at.z + 10}, {spot.x, spot.y, at.z + 10}, false, 26)) continue;
        if (i < 10 && !api.clear(p, {spot.x, spot.y, at.z + 10}, {to.x, to.y, at.z + 10}, false, 26)) continue;
        spot.z -= 96; // route points lie on the floor
        if (b.routeAt) b.route[--b.routeAt] = spot;
        else b.route[0] = spot;
        note(NoteStep, c, offset > 0 ? 3 : 2, spot, length);
        return;
    }
}

void Match::takeRoute(Bot& b, Obj c, Vec goal) {
    struct { Vec goal; Array<Vec> out; } args = {goal, {nullptr,0,0}};
    api.call(c->ptr(0x1ec), Route, &args);
    constexpr int Most = sizeof(b.route) / sizeof(*b.route);
    b.routeSize = b.routeAt = 0;
    b.legAt = -1;
    b.routeGoal = b.routeTo = goal;
    for (int i = 0; i < args.out.count(4096) && b.routeSize < Most; ++i) {
        Vec at = args.out.data[i];
        if (!b.routeSize || (at - b.route[b.routeSize-1]).size2() > 30*30) b.route[b.routeSize++] = at;
    }
    if (args.out.data) freeArray(args.out.data);
}

// Busy feet that go nowhere look worse than standing still. Send the bot somewhere far.
void Match::pacing(Bot& b, Obj c, Obj p) {
    constexpr int Most = sizeof(b.trail) / sizeof(*b.trail);
    if (now < b.nextTrail) return;
    b.nextTrail = now + .5f;
    Obj action = c->ptr(0x3dc);
    if (now - b.lastSeen < 2 || b.phase == 2 || (action && action->type("FoxAIAction_FightStationary"))) {
        b.trailSize = 0;
        return;
    }
    if (b.trailSize == Most) {
        for (int i = 1; i < Most; ++i) b.trail[i-1] = b.trail[i];
        --b.trailSize;
    }
    b.trail[b.trailSize++] = p->pos();
    if (b.trailSize < Most) return;
    Vec centre{};
    float length = 0, reach = 0;
    for (int i = 0; i < Most; ++i) {
        centre = centre + b.trail[i] * (1.f / Most);
        if (i) length += root((b.trail[i] - b.trail[i-1]).xy());
    }
    for (Vec& at : b.trail) {
        float d = (at - centre).xy();
        if (d > reach) reach = d;
    }
    if (length < 800 || reach > 350*350) return;
    ++stats.pacing;
    note(NotePacing, c, b.plan, p->pos(), length, root(reach));
    b.trailSize = 0;
    if (b.plan == Roam && b.place >= 0) places[b.place].closed = now + 60;
    b.plan = NoPlan;
    b.chaseUntil = 0;
}

// AFoxAIControllerInterface::ProcessBehaviorEvent. A lost path ends the walk, and the game's fallback then turns the
// bot around towards a random spawn point. Keep the walk: stride() makes the game search again from here.
void __fastcall IdlerMethods::event(Obj c, void*, Array<const wchar_t>* name, Obj by, Obj to, Vec at) {
    using Stock = void(__thiscall*)(Obj, Array<const wchar_t>*, Obj, Obj, Vec);
    Match& m = *c->at<IdlerMethods*>(0)->owner;
    Bot* b = m.active ? m.find(c) : nullptr;
    if (b && b->travels && name && name->size > 12 && name->data[0] == L'P' && name->data[4] == L'N' &&
        name->data[7] == L'F') return; // PathNotFound
    reinterpret_cast<Stock>(0x00d37a60)(c, name, by, to, at);
}

void Match::hear(Obj c, Obj p, int spent) {
    if (spent <= 0) return;
    for (auto& s : shots)
        if (s.pawn.get() == p) { s.at = p->pos(); s.time = now; return; }
    Shot& s = shots[shotNext++ & 15];
    s.pawn.set(p);
    s.at = p->pos();
    s.time = now;
    s.team = teamOf(c);
}

// Players fire shots that bots can hear too.
void Match::listen(Obj c) {
    Obj p = c->ptr(0x1cc);
    if (c->deleted() || !alive(p) || !p->is("FoxPawn")) return;
    Obj item = p->ptr(0x3d0);
    if (item && !item->is("FoxWeapon")) item = nullptr;
    int used = item ? item->num(0x4d8) : 0;
    Human* slot = nullptr;
    for (auto& h : humans) {
        if (h.controller.get() == c) { slot = &h; break; }
        if (!slot && !h.controller.get()) slot = &h;
    }
    if (!slot) return;
    if (slot->controller.get() == c && item && slot->item.get() == item && used > slot->used) hear(c, p, used - slot->used);
    if (slot->controller.get() != c) slot->beacon = 0;
    // An MK2 is bought as a beacon with a grip. The game has no use for a grip on a beacon.
    if (item && item->is("FoxWeapon_BotTargeterBase")) {
        slot->beacon = item->ptr(0x7bc + 32) ? 1 : 0;
        if (slot->item.get() != item || item->at<Byte>(0xc94) != 1) slot->since = now; // TargetingState, it fires after 3 s of aiming
        if (!buyer || slot->since < buyer->since) buyer = slot;
    }
    slot->controller.set(c);
    slot->item.set(item);
    slot->used = used;
}

// The profile of a bought bot: of the beacon that its owner held last. A running bot keeps its own.
const Profile* Match::profileOf(Obj p) {
    for (auto& b : bots) if (b.bought && b.pawn.get() == p) return b.bought;
    Obj pri = p->ptr(0xe44), owner = pri && !pri->deleted() ? pri->ptr(0x9c) : nullptr;
    for (auto& h : humans) if (owner && h.controller.get() == owner) return &log().bought[h.beacon];
    return &log().bought[0];
}

// The game gives every depot bot the gun that one preset names, and reads the name when the beacon fires.
void Match::equip() {
    Obj depot = api.depot.get();
    if (!depot) return;
    auto& gun = depot->at<Array<const wchar_t>>(0xb0);
    if (!armed) stockGun = gun;
    const Profile* next = buyer ? &log().bought[buyer->beacon] : nullptr;
    armed = next && next->features && next->gun.size;
    gun = armed ? next->gun : stockGun;
}

// Gives a bought bot the name from the settings. The game names it "<owner>'s Assault AI".
void Match::christen(Obj c, Obj p) {
    constexpr int Name = 0x1d8, Most = 64;
    Obj own = c->ptr(0x1d0), owner = p->ptr(0xe44);
    if (!owner || owner->deleted()) return;
    // The owner can hold a beacon of the other kind later, so keep the kind of each bot.
    Named* entry = nullptr;
    for (auto& n : named) if (n.pawn.get() == p) entry = &n;
    if (!entry) {
        entry = &named[namedNext++ & 15];
        entry->pawn.set(p);
        entry->kind = profileOf(p) - log().bought;
    }
    auto& pattern = log().bought[entry->kind].name;
    auto& from = owner->at<Array<const wchar_t>>(Name);
    wchar_t text[Most];
    int n = 0;
    for (int i = 0; i < pattern.count(Most) - 1; ++i) {
        if (pattern.data[i] != 1) { if (n < Most - 1) text[n++] = pattern.data[i]; continue; }
        for (int k = 0; k < from.count(256) - 1 && n < Most - 1; ++k) text[n++] = from.data[k];
    }
    if (!n) return;
    text[n++] = 0;
    auto& old = own->at<Array<const wchar_t>>(Name);
    bool same = old.count(256) == n;
    for (int i = 0; same && i < n; ++i) same = old.data[i] == text[i];
    if (same) return;
    struct { Array<const wchar_t> name; } args = {{text, n, n}};
    api.call(own, Rename, &args);
}

// Points that the owner gets for a kill by a bought bot. The game has one value for all of them and reads it at the kill,
// right after the shot. Null gives the game its own value back.
void Match::reward(const Profile* bought) {
    Obj type = gri ? gri->ptr(0x29c) : nullptr, rules = type ? type->ptr(0x154) : nullptr;
    if (!rules) return;
    if (scoring.get() != rules) { scoring.set(rules); standard = rules->num(0x60); }
    rules->num(0x60) = bought ? bought->reward : standard;
}

// The nearest enemy who fights the owner, as a person beside the owner would notice it: he hit the owner, shoots towards
// the owner, or the owner shoots at him.
Obj Match::foeOf(Bot& b, Obj c, Obj owner) {
    Obj best = nullptr;
    float nearest = b.bought->help * b.bought->help;
    auto fired = [&](Obj who) {
        for (auto& s : shots) if (now - s.time < 1 && s.pawn.get() == who) return true;
        return false;
    };
    bool shooting = fired(owner);
    Obj other = world->ptr(0x460);
    for (int i = 0; other && i < 512; ++i, other = other->ptr(0x1d8)) {
        Obj foe = other->ptr(0x1cc);
        if (!enemy(c, foe)) continue;
        float d = (foe->pos() - owner->pos()).size2();
        if (d >= nearest) continue;
        if (!(now < b.ownerHit && owner->ptr(0x3a0) == other) && !(shooting && aside(owner, foe) < 12) &&
            !(aside(foe, owner) < 15 && fired(foe))) continue;
        if (!api.clear(owner, eyes(owner->pos()), eyes(foe->pos()), false)) continue;
        nearest = d;
        best = foe;
    }
    return best;
}

// Turns a bought bot that has nobody to fight towards the enemy who fights its owner, after the time a person needs.
void Match::help(Bot& b, Obj c, Obj p) {
    if (now < b.nextHelp || b.bought->help <= 0) return;
    b.nextHelp = now + .1f;
    Obj owner = ownerOf(p);
    if (!owner) { b.ownerHealth = 0; b.helpAt = 0; return; }
    if (owner->num(0x2dc) < b.ownerHealth) b.ownerHit = now + 2;
    b.ownerHealth = owner->num(0x2dc);
    if (b.toss || b.dazed || now < b.hitUntil || (b.target.get() && now - b.lastSeen < 1)) { b.helpAt = 0; return; }
    Obj foe = foeOf(b, c, owner);
    if (!foe) { b.helpAt = 0; return; }
    if (!b.helpAt) { b.helpAt = now + random(.2f, .45f) * tuning->reaction; return; }
    if (now < b.helpAt) return;
    b.helpAt = 0;
    b.nextHelp = now + 1.5f; // time to turn and to walk
    b.restUntil = 0;
    b.plan = NoPlan;
    b.chaseUntil = now + preset->chase * tuning->chase;
    note(NoteHelp, c, 0, foe->pos(), root((foe->pos() - p->pos()).size2()), 0, 0, foe->ptr(0x1e8));
    stopPressure(b, c, p);
    c->at<Obj>(0x400) = foe;
    lookAt(b, c, foe->pos(), 2);
    if (b.ordered) interrupt(b, c); else decide(c);
}

// Keeps a bought bot in the area of its owner: ends a chase that leads out of it, and a rest after the owner has left.
// Returns true when the bot has to leave a fight to stay close.
bool Match::leash(Bot& b, Obj p, Obj target, bool visible) {
    float area = b.bought->area * b.bought->area, rest = 1.35f * b.bought->follow + 200;
    Obj owner = ownerOf(p);
    if (owner) b.home = owner->pos();
    float gap = (b.home - p->pos()).size2();
    if (gap > rest*rest && !b.toss) b.restUntil = 0;
    if (b.plan && b.plan != Escort && b.plan != Withdraw && (b.goal - b.home).size2() > area) b.plan = NoPlan;
    if (!target) return false;
    Vec foe = visible || b.lastSeen < 0 ? target->pos() : b.lastKnown;
    if ((foe - b.home).size2() < area) return false;
    b.chaseUntil = 0;
    return owner && gap > .6f * area && now > b.hitUntil;
}

// Runs beside an owner who moves, and stands guard around one who stays.
void Match::escort(Bot& b, Obj c, Obj p) {
    if (now < b.until) return;
    Obj owner = ownerOf(p);
    Vec at = p->pos(), way = owner ? owner->at<Vec>(0x134) : Vec{}, to;
    float speed = root(way.xy()), gap = root((b.home - at).size2()), follow = b.bought->follow;
    bool moves = speed > 150, found = false;
    if (!moves && gap < 1.35f * follow && random(0, 1) < .7f) {
        if (ordered(b, c)) interrupt(b, c);
        b.restUntil = now + random(2, 5);
        // Where the owner looks, or away from the owner.
        Vec out = at - b.home;
        int yaw = owner && random(0, 1) < .6f ? owner->num(0x64) : yawUnits(out.y, out.x);
        Vec look = facing(yaw + static_cast<int>(random(-50, 50) * 182));
        lookAt(b, c, at + look * 600, b.restUntil - now);
        note(NoteGuard, c, 0, at, gap);
        return;
    }
    if (moves) {
        Vec ahead = Vec{way.x, way.y, 0} * (1 / speed);
        for (int i = 0; i < 4 && !found; ++i) {
            int hand = i & 1 ? -b.side : b.side;
            Vec beside = {-ahead.y * hand, ahead.x * hand, 0};
            found = api.snap(b.home + ahead * (i < 2 ? .9f * speed : 200) + beside * (.5f * follow), {100,100,200}, to) &&
                    api.clear(p, eyes(b.home), eyes(to), false);
            if (found) b.side = hand;
        }
    } else {
        for (int i = 0; i < 4 && !found; ++i)
            found = freeSpot(p, b.home, .45f * follow, follow, to) && api.clear(p, eyes(b.home), eyes(to), false);
    }
    b.homeThen = b.home;
    if (!found && !api.snap(b.home, {200,200,200}, to) && !api.snap(b.home, {600,600,400}, to)) {
        b.until = now + .5f;
        return;
    }
    b.glide = p->at<Vec>(0x134);
    if (ordered(b, c) && b.glide.xy() > 200*200) b.glideUntil = now + .25f;
    walk(b, c, p, Escort, to, gap);
}

void Match::travel(Bot& b, Obj c, Obj p, Obj target, bool visible) {
    Obj action = c->ptr(0x3dc);
    bool commanded = ordered(b, c);
    bool fighting = action && action->type("FoxAIAction_FightStationary");
    if (b.walkSince || b.phase) { b.plan = NoPlan; return; }
    Vec at = p->pos();
    bool away = (b.plan == Withdraw && now - b.planSince < 2.5f) || (b.bought && leash(b, p, target, visible));
    float distance = target ? root((target->pos() - at).size2()) : 0;
    if (now < b.restUntil) {
        if (!visible && now > b.hitUntil) return;
        b.restUntil = 0;
    }
    if (visible && distance < b.range && !away) {
        // In range and in sight: end the walk, the fight action takes over.
        if (b.sprinting) sprint(b, c, p, false);
        if (commanded) interrupt(b, c);
        b.plan = NoPlan;
        return;
    }
    if (fighting && !(b.bought && away)) return;
    bool failed = b.pathFailed;
    b.pathFailed = false;
    Vec to;
    if (b.plan) {
        Vec gap = b.goal - at;
        float left = root(gap.xy());
        bool high = gap.z > 180 || gap.z < -180;
        // Choose the next place before the bot gets there, so it keeps walking.
        bool arrived = !high && left < (b.plan == Roam ? 350.f : b.plan == Withdraw ? 60.f : 150.f);
        if (failed || now > b.planUntil) {
            note(failed ? NoteNoPath : NoteGiveUp, c, b.plan, b.goal, left, now - b.planSince, b.place);
            if (b.plan == Roam && b.place >= 0) {
                Place& q = places[b.place];
                // Two bots found no way there and nobody ever arrived: leave it for this match.
                if (failed && b.failures < 2) q.closed = now + (++q.fails > 1 && q.used[0] < 0 && q.used[1] < 0 ? 1.e6f : 40.f);
                else if (!failed) q.closed = now + 25;
            } else b.chaseUntil = 0;
            if (b.plan == Escort) {
                // The owner stands where no path leads. Wait here and try again.
                b.failures = 0;
                b.until = now + random(1.5f, 3);
            }
            b.plan = NoPlan;
            if (b.failures >= 2) {
                b.nextNav = 0;
                return;
            }
        } else if (arrived) {
            ++stats.arrivals;
            note(NoteArrive, c, b.plan, b.goal, now - b.planSince, 0, b.place);
            int was = b.plan;
            b.plan = NoPlan;
            if (was == Roam && b.place >= 0) {
                places[b.place].used[b.team == 1 ? 1 : 0] = now;
                for (int i = 3; i > 0; --i) b.past[i] = b.past[i-1];
                b.past[0] = b.place;
            } else if (was == Withdraw) {
                if (b.sprinting) sprint(b, c, p, false);
                b.restUntil = now + b.rest;
                b.chaseUntil = b.restUntil + 2;
                lookAt(b, c, b.lastKnown, b.rest);
                return;
            } else if (was == Hunt) {
                // Nobody here: look around the next corner in the direction the enemy went.
                Vec way = b.lastMove.xy() > 100*100 ? b.lastMove * (1 / root(b.lastMove.xy())) : facing(p->num(0x64));
                b.chaseUntil = 0;
                if (api.snap(b.goal + way * 900, {250,250,200}, to) && (to - at).xy() > 400*400) {
                    walk(b, c, p, Search, to, 0);
                    return;
                }
            }
        } else if (b.plan == Escort && now - b.sent > .5f && (b.home - b.homeThen).size2() > (90000 + .06f * gap.size2())) {
            escort(b, c, p); // the owner went on
            return;
        } else if (b.plan == Advance && (target ? (target->pos() - b.goal).xy() > 500*500 : true)) {
            b.plan = NoPlan;
        } else if (target && !visible && now < b.chaseUntil && b.plan != Hunt && b.plan != Withdraw && b.lastSeen > 0) {
            b.plan = NoPlan; // a fresh trail beats any other walk
        } else {
            if (!commanded && now - b.sent > (commands(c) ? .7f : 0)) order(b, c, b.goal);
            if (b.sprinting) {
                if (p->value(0x660) < 300 || (b.plan != Withdraw && (left < 500 || now < b.hitUntil))) sprint(b, c, p, false);
            } else if (on(Sprinting) && (b.plan == Escort ? left > 1200 : b.plan == Roam && left > 1800) &&
                       now - b.lastSeen > 4 && now > b.hitUntil + 3 &&
                       now - b.sprintSince > 6 && p->value(0x660) > .9f * p->value(0x664) && p->at<Byte>(0x94) == 1) {
                sprint(b, c, p, true);
            }
            if (b.plan != Roam || !on(Noise) || now < b.nextNoise) return;
            b.nextNoise = now + .5f;
            Shot* heard = nullptr;
            float nearest = 3000*3000;
            for (auto& s : shots) {
                if (now - s.time > .8f || !enemy(c, s.pawn.get())) continue;
                float d = (s.at - at).size2();
                if (d < nearest) { nearest = d; heard = &s; }
            }
            if (!heard) return;
            b.nextNoise = now + random(5, 9);
            if (random(0, 1) < .35f) return;
            Vec blur = facing(heading()) * random(0, 400);
            if (!api.snap(heard->at + blur, {200,200,200}, to)) return;
            ++stats.noises;
            if (b.sprinting) sprint(b, c, p, false);
            walk(b, c, p, Investigate, to, root(nearest));
            return;
        }
    }
    if (target && now < b.chaseUntil) {
        if (visible) { if (api.snap(target->pos(), {200,200,200}, to)) { walk(b, c, p, Advance, to, distance); return; } }
        else if (b.lastSeen > 0) {
            if (api.snap(b.lastKnown + b.lastMove * .8f, {250,250,200}, to) || api.snap(b.lastKnown, {200,200,200}, to)) {
                walk(b, c, p, Hunt, to, now - b.lastSeen);
                return;
            }
            b.chaseUntil = 0;
        } else if (api.snap(target->pos(), {300,300,200}, to)) { walk(b, c, p, Hunt, to, -1); return; } // who shot me?
    }
    if (b.bought) return escort(b, c, p);
    if (game->type("FoxGameMP_PL") && alive(tank) && random(0, 1) < .6f &&
        api.snap(tank->pos() + facing(heading()) * random(500, 1400), {250,250,300}, to) && (to - at).xy() > 600*600) {
        b.place = -1; // the side that does not escort the Scorpion goes after it
        walk(b, c, p, Roam, to, 0);
        return;
    }
    b.place = choosePlace(b, p);
    if (b.place >= 0) walk(b, c, p, Roam, places[b.place].at, 0);
}
