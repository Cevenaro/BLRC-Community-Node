// Adapted from orders, nav, unstick, domination and siege (see LICENSE).
// ChoosePlayerStart evaluates every candidate with this method before it
// chooses a spawn. Keep team, enemy, LOS and objective scoring native. Only
// demote off-mesh starts for ordinary bots; never toggle shared bEnabled flags.
float __fastcall MultiplayerMethods::rate(Obj g, void*, Obj start, UInt team, Obj c, void* animations) {
    using StockRating = float(__thiscall*)(Obj, Obj, UInt, Obj, void*);
    auto stock = reinterpret_cast<StockRating>(0x00cabd00);
    // The lobby stays loaded under the match, and the game counts its start, far below the map, as one of the match.
    Obj level = start ? start->ptr(0x28) : nullptr, map = level ? level->ptr(0x28) : nullptr;
    if (map && map->ptr(0x28) && map->ptr(0x28)->name("FoxEntry")) return -20000;
    float rating = stock(g, start, team, c, animations);
    if (!c || !ordinary(c) || !start || start->deleted() || !(start->num(0x2a0) & 1) ||
        rating <= -9999 || start->ptr(0xd8) != g->ptr(0xd8)) return rating;
    Match& m = *g->at<MultiplayerMethods*>(0)->owner;
    if (!m.active || !playing(g) || m.multiplayer.instance.get() != g) return rating;
    ++m.stats.rated;
    int i = 0;
    while (i < m.startCount && m.starts[i].actor.get() != start) ++i;
    bool valid;
    if (i < m.startCount) valid = m.starts[i].valid;
    else {
        Vec anchor;
        valid = m.api.snap(start->pos(), {64,64,160}, anchor);
        if (i < 256) {
            m.starts[i].actor.set(start);
            m.starts[i].valid = valid;
            ++m.startCount;
        }
    }
    if (valid) return rating;
    ++m.stats.offMesh;
    // Keep an eligible fallback above ChoosePlayerStart's -9999 floor when
    // the entire spawn group lacks mesh, rather than returning no spawn.
    return -9500.f + clamp(rating * .04f, -400, 400);
}

// Sample validated anchors instead of taking ownership of a UE3-allocated array.
bool Match::freeSpot(Obj p, Vec center, float low, float high, Vec& out, Obj point) {
    float best = -1;
    int yaw = static_cast<int>(random(0, 65536));
    for (int j = 0; j < 8; ++j) {
        Vec spot;
        Vec candidate = center + facing(yaw + j * 8192) * random(low, high);
        if (!api.snap(candidate, {64,64,160}, spot)) continue;
        float distance = (spot-center).xy();
        if (distance < low*low || distance > high*high || (point && !api.inside(point, spot))) continue;
        float clearance = 800*800;
        Obj other = world->ptr(0x460);
        for (int i = 0; other && i < 512; ++i, other = other->ptr(0x1d8)) {
            Obj pawn = other->ptr(0x1cc);
            if (pawn && pawn != p && alive(pawn)) {
                float d = (spot-pawn->pos()).size2();
                if (d < clearance) clearance = d;
            }
        }
        if (clearance > best && clearance > 70*70) { out = spot; best = clearance; }
    }
    return best >= 0;
}

void Match::recover(Bot& b, Obj c, Obj p, bool visible, bool fresh) {
    Vec at = p->pos();
    Obj nav = c->ptr(0x1ec);
    // Consume path failures before the next AIErrorThresholdReached suicide.
    bool failure = b.errorLimit > 0 && c->value(0x480) >= b.errorLimit;
    if (failure) {
        c->value(0x480) = 0;
        ++stats.pathErrors;
        note(NotePathErrors, c, 0, at);
    }
    // Several goals without a path from one spot: the spot is cut off, not the goals.
    if (b.failures >= 2) failure = true;
    if (failure) {
        b.failures = 0;
        b.walkSince = 0;
        if (b.stage < 1) b.stage = 1;
        b.stuck = at;
    }
    if (!nav) {
        if (failure) interrupt(b, c);
        return;
    }
    int onMesh = 0;
    api.call(nav, OnMesh, &onMesh);
    Vec spot;
    if (onMesh & 1) b.offSince = 0;
    else if (!b.offSince) b.offSince = now;
    bool rescue = !visible && b.offSince && now - b.offSince >= 1.5f;
    if (fresh && !(onMesh & 1) && !api.snap(at, {64,64,160}, spot)) rescue = true;
    if (b.walkSince) {
        float left = root((b.walkTo - at).xy());
        if (left < 60 || now - b.walkSince > 4) b.walkSince = 0;
        else if (!visible && now - b.walkSince > 1.5f && b.walkDistance - left < 40) {
            spot = b.walkTo;
            rescue = true;
        } else if (!visible) return;
        else b.walkSince = 0;
    }
    if (rescue) {
        bool valid = b.walkSince != 0 || api.snap(at, {2000,2000,400}, spot);
        if (valid && (spot-at).xy() < 2000*2000 && (spot-at).size2() > 40*40) {
            struct { Vec at; int ok; } args = {spot, 0};
            api.call(p, SetLocation, &args); // collision-aware; never edit Actor.Location
            if (args.ok) {
                ++stats.placed;
                note(NotePlaced, c, 0, spot, root((spot-at).size2()));
            }
        }
        b.walkSince = 0;
        b.offSince = b.stuckSince = now;
        interrupt(b, c);
        return;
    }
    // A bot holding a CP or already standing at its scripted destination
    // is not stuck. Idle scripted state often survives arrival on v1.40.
    Obj point = b.point.get();
    bool arrived = now < b.restUntil || (point && b.phase == 2 && !point->deleted() && api.inside(point, at)) ||
                   (b.ordered && (b.goal-at).size2() < 80*80);
    if (!failure && (visible || (at-b.stuck).xy() > 80*80 || !c->at<Byte>(0x47d) || arrived)) {
        b.stuck = at;
        b.stuckSince = now;
        b.stage = 0;
        return;
    }
    if (!failure && now - b.stuckSince < (b.plan ? 1.6f : 3.f)) return;
    ++stats.recoveries;
    b.stuckSince = now;
    note(NoteStuck, c, b.stage, at);
    if (b.sprinting) sprint(b, c, p, false);
    if (b.plan == Roam && b.place >= 0) places[b.place].closed = now + 20;
    b.plan = NoPlan;
    b.chaseUntil = 0;
    interrupt(b, c);
    bool blocked = false;
    Obj other = world->ptr(0x460);
    for (int i = 0; other && i < 512; ++i, other = other->ptr(0x1d8)) {
        Obj pawn = other->ptr(0x1cc);
        if (pawn != p && alive(pawn) && (pawn->pos()-at).size2() < 110*110) { blocked = true; break; }
    }
    int stage = b.stage++;
    if (!stage && !blocked) {
        hop(b, c, p, c->at<Vec>(0x444), true); // a new goal follows at once
        return;
    }
    if (!freeSpot(p, at, stage < 2 ? 80.f : 250.f, stage < 2 ? 220.f : 600.f, spot)) {
        if ((!failure && stage < 2) || !api.snap(at, {2000,2000,400}, spot)) return;
    }
    b.walkTo = spot;
    b.walkDistance = root((spot-at).xy());
    b.walkSince = now;
    order(b, c, spot);
}

static bool changing(Obj point, int team) {
    int state = point->num(0x2e4);
    if (named(state, "Contested") || (named(state, "Capturing") && point->num(0x2b8) == team)) return true;
    if (point->num(0x2b4) != team) return false;
    if (named(state, "Uncapturing")) return true;
    struct Present { int team; float amount, overload; Array<Obj> pawns; };
    auto& info = point->at<Array<Present>>(0x2a8);
    for (int i = 0; i < info.count(8); ++i)
        if (info.data[i].team != team && info.data[i].pawns.count(64)) return true;
    return false;
}

void Match::objectives(Bot& b, Obj c, Obj p, bool visible) {
    if (b.team < 0 || b.team > 1) return;
    Vec at = p->pos();
    bool commanded = ordered(b, c);
    bool siege = game->type("FoxGameMP_PL");
    if (siege) {
        if (!side || b.team != side->num(0x1dc) || !alive(tank) || !tank->is("FoxPawn_ScorpionTank")) {
            if (commanded && b.phase) interrupt(b, c);
            b.phase = 0;
            return;
        }
        b.phase = (tank->pos()-at).xy() > 1200*1200 ? 1 : 2;
    } else {
        auto& points = game->list(0x71c);
        Obj point = b.point.get();
        bool present = false;
        for (int i = 0; i < points.count(32); ++i)
            if (point && point == points.data[i] && !point->deleted()) present = true;
        if (!present && b.phase) {
            if (commanded) interrupt(b, c);
            b.phase = 0;
            b.point.set(nullptr);
            b.until = now;
        }
        if (!b.phase) {
            if (now < b.until) return;
            b.until = now + random(6,12);
            if (random(0,100) >= 70) return;
            int bestTier = 4, fewest = 100, equal = 0;
            float closest = 0;
            bool rank = random(0,100) < 60;
            point = nullptr;
            for (int i = 0; i < points.count(32); ++i) {
                Obj cp = points.data[i];
                if (!cp || cp->deleted() || !cp->is("FoxGameObject_ControlPoint") ||
                    (now < b.bannedUntil && cp == b.banned.get())) continue;
                int mates = 0;
                for (auto& other : bots)
                    if (&other != &b && other.team == b.team && other.point.get() == cp) ++mates;
                int owner = cp->num(0x2b4);
                int tier = owner == -1 ? 0 : (mates < 3 && changing(cp,b.team)) ? 1 : owner != b.team ? 2 : 3;
                if (tier > bestTier) continue;
                if (tier < bestTier) equal = 0;
                float dist = (cp->pos()-at).size2();
                ++equal;
                if (tier < bestTier || (rank ? mates < fewest || (mates == fewest && dist < closest) :
                                         random(0,static_cast<float>(equal)) < 1)) {
                    point = cp;
                    bestTier = tier;
                    fewest = mates;
                    closest = dist;
                }
            }
            if (!point) return;
            b.point.set(point);
            note(NotePoint, c, 1, point->pos());
            b.phase = 1;
            b.phaseSince = now;
            b.defending = false;
            if (!freeSpot(p,point->pos(),0,150,b.goal,point)) b.goal = point->pos();
        }
        bool inside = api.inside(point, at);
        if (inside && b.phase == 1) {
            ++stats.captures; // arrival only; actual capture/scoring stays native
            b.phase = 2;
            b.until = now + 45;
        }
        if (b.phase == 2) {
            if (changing(point,b.team)) {
                if (b.until < now + 4) b.until = now + 4;
                b.defending = false;
            } else if (!b.defending && point->num(0x2b4) == b.team) {
                b.defending = true;
                ++stats.defended;
                b.until = now + random(5,15);
            }
        }
        if (b.phase == 1 ? now - b.phaseSince > 40 || b.pathFailed : now >= b.until) {
            note(NotePoint, c, b.phase == 1 ? 4 : 0, point->pos());
            if (b.phase == 1) { b.banned.set(point); b.bannedUntil = now + 20; }
            b.point.set(nullptr);
            b.phase = 0;
            b.until = now;
            if (commanded) interrupt(b, c);
            return;
        }
    }

    float range = b.phase == 1 ? 800.f : 3000.f;
    Obj target = b.target.get();
    bool fight = now < b.hitUntil || (visible && target && (target->pos()-at).size2() < range*range);
    if (!fight && commanded) {
        Obj other = world->ptr(0x460);
        float nearest = range * range;
        for (int i = 0; other && i < 512; ++i, other = other->ptr(0x1d8)) {
            Obj foe = other->ptr(0x1cc);
            if (!enemy(c,foe)) continue;
            float dist = (foe->pos()-at).size2();
            if (dist < nearest && api.see(c,foe)) {
                nearest = dist;
                c->at<Obj>(0x400) = foe;
                fight = true;
            }
        }
    }
    if (fight) {
        b.lastFight = now;
        if (commanded) interrupt(b,c);
        return;
    }
    if (siege && now < b.restUntil && (tank->pos()-b.tankAt).xy() > 400*400) b.restUntil = 0;
    if (now - b.lastFight < 1.5f || now < b.restUntil) return;
    float age = now - b.sent;
    if (siege) {
        if (b.phase == 2 && b.sent >= b.phaseSince && (b.goal-at).xy() < 90*90) {
            // Stand guard beside the Scorpion and look outwards.
            b.restUntil = now + random(3,7);
            b.phaseSince = now;
            Vec out = at - tank->pos();
            float length = root(out.xy());
            if (length > 1) lookAt(b, c, at + out * (600 / length), b.restUntil - now);
            note(NotePoint, c, 3, at);
            return;
        }
        if (commanded ? age < (b.phase == 2 ? 8 : 20) && (tank->pos()-b.tankAt).xy() < 500*500 :
                        age < .3f) return;
        b.tankAt = tank->pos();
        if (!freeSpot(p,b.tankAt,250,700,b.goal) && !api.snap(b.tankAt,{600,600,400},b.goal)) return;
        ++stats.escorts;
        note(NotePoint, c, 1, b.goal, age, b.routeSize * 1.f, commanded + b.ordered * 2);
    } else if (b.phase == 1) {
        if (commanded || age < 1) return;
    } else {
        Obj cp = b.point.get();
        if (!cp) return;
        if ((b.goal-at).xy() < 80*80 && b.sent >= b.phaseSince) {
            // On the spot. Stand guard and look outwards instead of walking in circles on the point.
            b.restUntil = now + random(4,8);
            b.phaseSince = now;
            Vec out = at - cp->pos();
            float length = root(out.xy());
            lookAt(b, c, at + (length > 60 ? out * (600 / length) : facing(heading()) * 600), b.restUntil - now);
            note(NotePoint, c, b.defending ? 3 : 2, at);
            return;
        }
        if (age < (commanded ? 6.f : .3f)) return;
        // A captured point needs no body on it. Guard it from around it.
        if (!b.defending || !freeSpot(p,cp->pos(),180,450,b.goal))
            if (!freeSpot(p,cp->pos(),0,150,b.goal,cp)) b.goal = cp->pos();
    }
    order(b,c,b.goal);
}
