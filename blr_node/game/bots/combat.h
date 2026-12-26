// Adapted from upstream tuning.cpp, bots.cpp and pressure.cpp (see LICENSE).
static int yawUnits(float y, float x) {
    float angle;
    __asm {
        fld y
        fld x
        fpatan
        fstp angle
    }
    return static_cast<int>(angle * (32768.f / 3.14159265f));
}

// AFoxAIControllerInterface::NativeGetAdjustedAimFor returns a Rotator via
// a hidden first argument. Only the individual ordinary Idler uses this path.
Rotation* __fastcall IdlerMethods::aim(Obj c, void*, Rotation* result, Obj item, Vec start) {
    using StockAim = Rotation*(__thiscall*)(Obj, Rotation*, Obj, Vec);
    auto stock = reinterpret_cast<StockAim>(0x00d2c850);
    auto out = stock(c, result, item, start);
    Match& m = *c->at<IdlerMethods*>(0)->owner;
    if (!out || !m.active || !machine(c)) return out;
    for (auto& b : m.bots) {
        if (b.controller.address != c) continue;
        if (b.bought) m.reward(b.bought);
        if (!b.warnings) break;
        Obj target = b.target.get();
        if (!alive(target) || c->ptr(0x400) != target || b.pawn.get() != c->ptr(0x1cc)) break;
        Vec delta = target->pos() - start;
        float distance = root(delta.size2());
        int miss = yawUnits(m.random(90, 150), distance < 200 ? 200 : distance);
        int center = yawUnits(delta.y, delta.x);
        // Preserve the native cone, but never let opposing Gaussian scatter
        // cancel the intentional miss or reverse sides within this engagement.
        int native = static_cast<short>(out->yaw - center);
        int offset = b.warningSide * miss;
        if (native * b.warningSide > 0) offset += native;
        out->yaw = center + offset;
        float jitter = static_cast<float>(miss) / 3;
        out->pitch += static_cast<int>(m.random(-jitter, jitter));
        b.aimOffset = offset;
        ++m.stats.aimUpdates;
        break;
    }
    return out;
}

// The factors of the level and of the settings for an enemy at this distance. They change gradually between the ranges.
Span Match::span(float distance) {
    auto both = [](const Span& a, const Span& z) -> Span {
        return {a.reaction * z.reaction, a.turn * z.turn, a.accuracy * z.accuracy};
    };
    const Span* given = tuning->spans;
    Span at[] = {both(preset->close, given[0]), both(preset->middle, given[1]), given[2]};
    float part = clamp((distance - tuning->close) / (tuning->distant - tuning->close), 0, 1) * 2;
    int i = part < 1 ? 0 : 1;
    part -= i;
    auto mix = [part](float a, float z) { return a + (z - a) * part; };
    return {mix(at[i].reaction, at[i+1].reaction), mix(at[i].turn, at[i+1].turn), mix(at[i].accuracy, at[i+1].accuracy)};
}

// Keeps the bot from firing for this long.
void Match::hold(Bot& b, Obj p, float seconds) {
    b.reaction = now + seconds;
    if (p->num(0x200) & 4096) return;
    ++stats.holds;
    b.holding = true;
    p->num(0x200) |= 4096;
    api.fire(p, false);
}

void Match::fight(Bot& b, Obj c, Obj p, Obj target, bool visible) {
    const Preset& cfg = *preset;
    float reactionScale = (1 + .4f * (.5f - b.skill / 100)) * tuning->reaction;
    float spreadScale = 1 + .3f * (.5f - b.skill / 100);
    Vec delta = target ? p->pos() - target->pos() : Vec{};
    float distance = target ? root(delta.size2()) : 3000;
    Span at = span(distance);
    reactionScale *= at.reaction;
    float near = clamp(2 * (tuning->distant - distance) / (tuning->distant - tuning->close) - 1, 0, 1);
    float faceScale = 1 + (cfg.face - 1) * near;
    if (b.target.get() != target || !target) {
        stopPressure(b, c, p);
        b.target.set(target);
        b.lastSeen = -100;
        b.engaged = 0;
        b.warnings = 0;
        b.blindUntil = b.blockedSince = 0;
    }
    if (visible) {
        if (b.looking && !b.pressure) stopLook(b, c);
        if (now - b.lastSeen > 1.5f) {
            ++stats.sights;
            b.engaged = now;
            Vec forward = facing(target->num(0x64));
            bool face = delta.x*forward.x + delta.y*forward.y >= .70710678f * root(delta.xy());
            float delay = face ? faceScale * random(cfg.faceMin, cfg.faceMax) :
                                 random(cfg.min, cfg.max) + random(.05f, .2f);
            b.warnings = face ? (random(0, 1) < .5f ? cfg.faceLow : cfg.faceHigh) : cfg.warnings;
            b.warningSide = random(0, 1) < .5f ? -1 : 1;
            b.lastWarning = b.aimOffset = 0;
            hold(b, p, reactionScale * delay);
            b.turnFrom = now + .4f * (b.reaction - now);
            note(NoteSight, c, face, target->pos(), distance, b.reaction - now, b.warnings, target->ptr(0x1e8));
            if (!b.ordered || distance <= 800 || b.phase == 2) decide(c);
        } else if (at.reaction > 1 && now - b.lastSeen > .25f && !b.holding) {
            // It comes back into sight after a moment. Slowed bots need a moment too, the others fire at once.
            hold(b, p, (at.reaction - 1) / at.reaction * reactionScale * faceScale * random(cfg.faceMin, cfg.faceMax));
        }
        b.lastSeen = now;
        b.chaseUntil = now + cfg.chase * tuning->chase;
        b.lastKnown = target->pos();
        b.lastMove = target->at<Vec>(0x134);
    }
    float range = clamp((distance - 1500) / 1500, 0, 1);
    float spread = (cfg.spread - 2 + 2 * range) * spreadScale;
    if (b.engaged) spread += 5 * clamp(1 - (now - b.engaged) / (1.5f * (1 + .4f * (.5f - b.skill / 100))), 0, 1);
    spread /= at.accuracy;
    if (b.bought) spread *= log().tuning.accuracy / tuning->accuracy; // the game divides by the one of the other bots
    c->value(0x3f0) = spread;

    Obj current = c->ptr(0x3dc);
    bool fighting = current && current->type("FoxAIAction_FightStationary");
    if ((p->pos() - b.stall).xy() > 60*60) {
        b.stall = p->pos();
        b.stillSince = now;
    }
    if (!target || now - b.lastSeen > .5f || fighting || distance > 5000 ||
        (b.pressure && (p->pos()-b.pressureFrom).xy() > 150*150)) {
        stopPressure(b, c, p);
        return;
    }
    if (!b.pressure) {
        if (!visible || !current || now - b.stillSince < 1.5f ||
            !(current->type("FoxAIAction_FollowPawn") || current == commands(c))) return;
        ++stats.pressure;
        note(NotePressure, c, 0, target->pos(), distance);
        b.pressure = true;
        b.pressureFrom = p->pos();
        b.nextBurst = now;
    }
    if (visible) lookAt(b, c, target->pos(), .5f);
    if (now >= b.nextBurst && (b.firing || (visible && !b.holding))) {
        b.firing = !b.firing;
        if (b.firing) ++stats.bursts;
        api.fire(p, b.firing);
        b.nextBurst = now + random(.3f, b.firing ? .7f : .8f);
    }
}

// Sets the damage of the gun of a bought bot, and gives the gun before it its own damage back. The game multiplies shots at
// players by the setting of the other bots.
void Match::strength(Bot& b, Obj item, Obj target) {
    using Damage = Array<float>;
    Obj gun = b.gun.get();
    if (gun != item) {
        if (gun && gun->at<Damage>(0x254).count(16) > 2) {
            gun->at<Damage>(0x254).data[0] = b.gunDamage[0];
            gun->at<Damage>(0x254).data[2] = b.gunDamage[1];
        }
        b.gun.set(item);
        if (!item) return;
    }
    if (!item || item->at<Damage>(0x254).count(16) < 3) return;
    float* damage = item->at<Damage>(0x254).data;
    if (gun != item) { b.gunDamage[0] = damage[0]; b.gunDamage[1] = damage[2]; }
    Obj foe = target ? target->ptr(0x1e8) : nullptr;
    float others = log().tuning.damage, scale = tuning->damage;
    if (foe && others > 0 && !foe->is("FoxAIControllerInterface")) scale /= others;
    damage[0] = b.gunDamage[0] * scale;
    damage[2] = b.gunDamage[1] * scale;
}

// A pawn's position is its middle, 96 above the floor.
static Vec eyes(Vec at) { return {at.x, at.y, at.z + 64}; }

// Keeps the target while the bot sees it, else takes the best of the nearest enemies the bot can notice.
Obj Match::acquire(Bot& b, Obj c, Obj p) {
    Obj old = c->ptr(0x400);
    if (old && !enemy(c, old)) old = c->at<Obj>(0x400) = nullptr;
    if (now < b.nextLook || b.dazed) return old;
    b.nextLook = now + random(.15f, .25f);
    constexpr int Most = 5;
    Obj near[Most];
    float far[Most];
    int count = 0;
    Vec at = p->pos();
    Obj other = world->ptr(0x460);
    for (int i = 0; other && i < 512; ++i, other = other->ptr(0x1d8)) {
        Obj foe = other->ptr(0x1cc);
        if (!enemy(c, foe)) continue;
        float d = (foe->pos() - at).size2();
        if (d > 7000.f * 7000.f && foe != old) continue;
        int k = count < Most ? count++ : Most;
        while (k > 0 && far[k-1] > d) {
            if (k < Most) { far[k] = far[k-1]; near[k] = near[k-1]; }
            --k;
        }
        if (k < Most) { far[k] = d; near[k] = foe; }
    }
    Obj best = nullptr;
    float score = 1.e30f;
    for (int i = 0; i < count; ++i) {
        Obj foe = near[i];
        float s = root(far[i]);
        if (foe == old) {
            if (now < b.blindUntil) continue;
            s *= .6f;
        }
        if (now < b.hitUntil && foe == b.attacker.get()) s *= .5f;
        if (s < score && api.see(c, foe)) { best = foe; score = s; }
    }
    if (best) {
        if (best != old) c->at<Obj>(0x400) = best;
        return best;
    }
    if (old && now >= b.chaseUntil) {
        note(NoteForget, c, 0, b.lastKnown, now - b.lastSeen, 0, 0, old->ptr(0x1e8));
        return c->at<Obj>(0x400) = nullptr;
    }
    return old;
}

UInt __fastcall FightMethods::start(Obj a, void*) {
    using Stock = UInt(__thiscall*)(Obj);
    Match& m = *a->at<FightMethods*>(0)->owner;
    Obj c = a->ptr(0x70);
    Obj p = c ? c->ptr(0x1cc) : nullptr;
    Vec speed{}, push{};
    if (p) { speed = p->at<Vec>(0x134); push = p->at<Vec>(0x140); }
    UInt ok = reinterpret_cast<Stock>(0x00d01010)(a);
    // The game stops the bot dead before every burst.
    Bot* b = p && m.active ? m.find(c) : nullptr;
    if (b) m.use(b->team, b->bought);
    if (b && m.on(Sidestep)) {
        p->at<Vec>(0x134) = speed;
        p->at<Vec>(0x140) = push;
        p->value(0x228) = p->value(0x22c);
    }
    return ok;
}

void __fastcall FightMethods::run(Obj a, void*, float delta) {
    using Stock = void(__thiscall*)(Obj, float);
    Match& m = *a->at<FightMethods*>(0)->owner;
    reinterpret_cast<Stock>(0x00d01100)(a, delta);
    Obj c = a->ptr(0x70);
    Bot* b = c && m.active ? m.find(c) : nullptr;
    if (b && m.now < b->stepUntil) c->at<Vec>(0x444) = b->step;
}

// Degrees between the direction a pawn faces and the target.
float Match::aside(Obj p, Obj target) {
    if (!target) return 0;
    Vec line = target->pos() - p->pos();
    int gap = static_cast<short>(yawUnits(line.y, line.x) - p->num(0x64));
    return (gap < 0 ? -gap : gap) * (360.f / 65536);
}

// Every frame. The game turns a bot at 330 degrees per second from the first frame, and bullets fly at the target
// wherever the body faces. Give the turn a delay, a speed-up and a slow-down, and hold the fire until it is done.
void Match::turning(Bot& b, Obj p) {
    if (!on(Turning)) return;
    const Preset& cfg = *preset;
    int gap = static_cast<short>(p->num(0x3b4) - p->num(0x64));
    float left = (gap < 0 ? -gap : gap) * (360.f / 65536);
    Obj target = b.target.get();
    float most = cfg.turn * tuning->turn * span(target ? root((target->pos() - p->pos()).size2()) : 3000).turn;
    float want = clamp(20 + left * 8, 0, most);
    if (now < b.turnFrom) want = 15;
    float faster = b.turnRate + passed * most / .2f;
    b.turnRate = want < faster ? want : faster;
    p->num(0x194) = static_cast<int>(b.turnRate * 182.04f);
    if (!b.holding && target && now - b.lastSeen < .2f && aside(p, target) > 35) {
        b.holding = true;
        b.reaction = now;
        p->num(0x200) |= 4096;
        api.fire(p, false);
        b.firing = false;
    }
}

// The game marks a bot that a flash grenade hit, but only the screen of a player reacts to the mark.
void Match::blinded(Bot& b, Obj c, Obj p) {
    bool dazed = on(Flashed) && p->num(0x464) & 8192;
    if (dazed != b.dazed) note(NoteBlind, c, dazed, p->pos());
    b.dazed = dazed;
    if (!dazed) return;
    b.blindUntil = now + .2f;
    b.reaction = now + .3f;
    if (b.holding) return;
    b.holding = true;
    p->num(0x200) |= 4096;
    api.fire(p, false);
    stopPressure(b, c, p);
}

void Match::stance(Bot& b, Obj p, bool crouch) {
    if (((p->num(0x1fc) & 8) != 0) == crouch) return;
    api.flag(p, Crouch, crouch);
    b.crouched = crouch;
    if (crouch) ++stats.crouches;
    note(NoteCrouch, b.controller.get(), crouch, p->pos());
}

// A bullet from a bot at this spot reaches the chest or the head of the target.
bool Match::firingSpot(Obj p, Vec from, Vec to) {
    return api.clear(p, eyes(from), {to.x, to.y, to.z + 20}, true) || api.clear(p, eyes(from), eyes(to), true);
}

// Sidesteps between bursts, closes in or backs off to the weapon's range, and leaves spots where walls eat the bullets.
void Match::footwork(Bot& b, Obj c, Obj p, Obj target, bool visible) {
    Obj current = c->ptr(0x3dc);
    bool fighting = visible && current && current->type("FoxAIAction_FightStationary");
    if (!fighting) {
        b.stepUntil = b.blockedSince = 0;
        if (p->num(0x1fc) & 8) stance(b, p, false);
        return;
    }
    if (b.sprinting) sprint(b, c, p, false);
    if (b.toss == 2) { b.stepUntil = 0; return; }
    b.restUntil = 0;
    const Preset& cfg = *preset;
    Vec at = p->pos(), to = target->pos(), line = to - at;
    float distance = root(line.xy());
    if (on(Relocate) && now >= b.nextClear) {
        b.nextClear = now + .25f;
        if (firingSpot(p, at, to)) b.blockedSince = 0;
        else if (!b.blockedSince) b.blockedSince = now;
    }
    bool blocked = b.blockedSince && now - b.blockedSince > .7f;
    if (!blocked && now < b.stepUntil && (at - b.step).xy() > 40*40) {
        if (b.jumpStep && p->at<Vec>(0x134).xy() > 350*350) {
            b.jumpStep = false;
            b.nextJump = now + random(3, 6);
            struct { int updating, ok; } args = {};
            api.send(p, Jump, &args);
            if (args.ok) note(NoteJump, c, 1, at, distance);
        }
        return;
    }
    if (now < b.nextStep) return;
    if (blocked) {
        // It sees the target through a gap that stops bullets. Find a spot with a free line, or walk to the target.
        Vec spot;
        for (int i = 0; i < 6; ++i) {
            Vec candidate = at + facing(heading()) * random(150, 600);
            if (!api.snap(candidate, {48,48,120}, spot) || !firingSpot(p, spot, to)) continue;
            stance(b, p, false);
            b.step = spot;
            b.stepUntil = now + root((spot - at).xy()) / 450 + .3f;
            b.nextStep = b.stepUntil;
            b.blockedSince = 0;
            ++stats.relocations;
            note(NoteBlocked, c, 1, spot, distance, 0, 0, target->ptr(0x1e8));
            return;
        }
        b.nextStep = now + .5f;
        if (now - b.blockedSince < 2) return;
        note(NoteBlocked, c, 0, to, distance, 0, 0, target->ptr(0x1e8));
        b.blindUntil = now + 3;
        b.chaseUntil = now + cfg.chase * tuning->chase + 3;
        b.blockedSince = 0;
        return;
    }
    Vec look = facing(target->num(0x64));
    bool duel = distance < 1100 && -(line.x*look.x + line.y*look.y) > .85f * distance;
    if (!on(Sidestep) || random(0, 1) >= cfg.step * tuning->sidestep) {
        float pause = random(.35f, .9f);
        // Crouching belongs to a face-to-face duel where the bot stands its ground, not to long shots or walking.
        if (on(DuelCrouch) && duel && now >= b.nextDuel && random(0, 1) < .3f) {
            stance(b, p, true);
            pause = random(.7f, 1.3f);
            b.nextDuel = now + random(4, 8);
        } else stance(b, p, false);
        b.stepUntil = 0;
        b.nextStep = now + pause;
        note(NoteHold, c, p->num(0x1fc) & 8 ? 1 : 0, at, distance, pause);
        return;
    }
    stance(b, p, false);
    Obj item = p->ptr(0x3d0);
    float ideal = item && item->is("FoxWeapon_ShotgunBase") ? 350.f : item && item->type("FoxWeapon_SMG") ? 900.f : 1400.f;
    float toward = clamp((distance - ideal) / ideal, -.8f, .8f);
    if (distance < 1) distance = 1;
    Vec ahead = line * (1 / distance);
    if (random(0, 1) < .55f) b.side = -b.side;
    for (int i = 0; i < 4; ++i) {
        int turn = i & 1 ? -b.side : b.side;
        Vec way = {-ahead.y * turn + ahead.x * toward, ahead.x * turn + ahead.y * toward, 0};
        float length = root(way.xy()), reach = random(180, 380) * (i < 2 ? 1 : .6f);
        Vec spot, candidate = at + way * (reach / length);
        if (!api.snap(candidate, {32,32,100}, spot) || (spot - candidate).xy() > 60*60) continue;
        if (!api.clear(p, at, spot, false, 24) || !firingSpot(p, spot, to)) continue;
        b.side = turn;
        b.step = spot;
        b.stepUntil = now + reach / 500 + .25f;
        b.jumpStep = on(DuelJump) && distance < 900 && now >= b.nextJump && random(0, 1) < .4f;
        b.nextStep = now + random(.1f, .25f);
        ++stats.steps;
        note(NoteStep, c, turn > 0 ? 1 : 0, spot, distance, toward);
        return;
    }
    b.nextStep = now + random(.3f, .6f);
}

float __fastcall MultiplayerMethods::spread(Obj g, void*) {
    Match& m = *g->at<MultiplayerMethods*>(0)->owner;
    return m.active ? 1 / m.log().tuning.accuracy : 1;
}
float __fastcall MultiplayerMethods::damage(Obj g, void*) {
    Match& m = *g->at<MultiplayerMethods*>(0)->owner;
    return m.active ? m.log().tuning.damage : 1;
}
