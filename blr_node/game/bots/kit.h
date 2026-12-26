// The bot's kit: reload in quiet, the right gun, the knife, a way out, and flash grenades.

static Obj weaponIn(Obj p, int type) {
    Obj bag = p->ptr(0x3cc), item = bag ? bag->ptr(0x1c8) : nullptr;
    for (int i = 0; item && i < 16; ++i, item = item->ptr(0x1c8))
        if (item->is("FoxWeapon") && item->at<Byte>(0x4ba) == type &&
            (type < 2 || item->is("FoxWeapon_GrenadeBase"))) return item;
    return nullptr;
}
static int loaded(Obj item) { return item ? item->num(0x4e0) : 0; }
static bool busy(Obj p) { return p->at<Byte>(0x651) != 0 || (p->num(0x468) & 0x200) != 0; }

void Match::equip(Bot& b, Obj c, Obj p, Obj item, float distance) {
    api.send(p->ptr(0x3cc), Equip, &item);
    b.nextSwap = now + 2.5f;
    note(NoteWeapon, c, item->at<Byte>(0x4ba), p->pos(), distance);
}

void Match::weapons(Bot& b, Obj c, Obj p, Obj target, bool visible) {
    if (!on(Swap) || now < b.nextSwap || b.toss || busy(p)) return;
    b.nextSwap = now + .2f;
    Obj item = p->ptr(0x3d0), first = weaponIn(p, 0), second = weaponIn(p, 1);
    if (!item || !first || !second || (item != first && item != second)) return;
    Obj other = item == first ? second : first;
    Obj shotgun = second->is("FoxWeapon_ShotgunBase") ? second : first->is("FoxWeapon_ShotgunBase") ? first : nullptr;
    if (visible) {
        float distance = root((target->pos() - p->pos()).size2());
        Obj want = item;
        if (shotgun) {
            if (distance < 600 && loaded(shotgun)) want = shotgun;
            else if (distance > 950 && loaded(shotgun == first ? second : first)) want = shotgun == first ? second : first;
        }
        // Drawing the other gun is faster than reloading in front of an enemy.
        if (!loaded(item) && loaded(other) && distance < 1500) want = other;
        if (want != item) equip(b, c, p, want, distance);
    } else if (now - b.lastSeen > 2.5f && now > b.hitUntil + 1) {
        Obj usual = shotgun ? shotgun : first;
        if (item != usual) equip(b, c, p, usual, 0);
        else if (item->num(0x4e4) > 0 && item->num(0x4e0) < .6f * (item->num(0x4e0) + item->num(0x4d8))) {
            note(NoteReload, c, 0, p->pos(), 0, 0, loaded(item));
            api.send(p, Reload);
            b.nextSwap = now + 4;
        }
    }
}

// Only an enemy that is already in reach: from behind, nose to nose around a corner, with an empty gun, or when the stab
// kills. The bot never walks up to somebody for it.
void Match::knife(Bot& b, Obj c, Obj p, Obj target, bool visible) {
    if (!on(Knife) || !visible || now < b.nextKnife || b.toss || busy(p)) return;
    Vec line = target->pos() - p->pos();
    float distance = root(line.size2());
    if (distance > 165 || aside(p, target) > 30) return;
    Obj item = p->ptr(0x3d0);
    Vec look = facing(target->num(0x64));
    bool behind = line.x*look.x + line.y*look.y > .5f * distance;
    bool surprise = distance < 110 && now - b.engaged < 1.2f;
    if (!item || !item->is("FoxWeapon") || (loaded(item) && target->num(0x2dc) > 125 && !behind && !surprise)) return;
    b.nextKnife = now + random(2, 3.5f);
    if (b.holding) return;
    api.fire(p, false);
    api.send(item, Melee);
    ++stats.stabs;
    note(NoteMelee, c, behind, target->pos(), distance, 0, target->num(0x2dc), target->ptr(0x1e8));
}

// Breaks the line of sight when it is badly hurt or has to reload, and comes back for the fight.
void Match::retreat(Bot& b, Obj c, Obj p, Obj target, bool visible) {
    if (!on(Retreat) || !visible || b.phase || b.walkSince || now < b.nextRetreat || b.plan == Withdraw || b.toss) return;
    Vec at = p->pos(), foe = target->pos();
    if ((foe - at).size2() < 450*450) return;
    bool hurt = p->num(0x2dc) < .35f * p->num(0x2e0) && now < b.hitUntil;
    bool dry = !loaded(p->ptr(0x3d0)) && !(on(Swap) && (loaded(weaponIn(p, 0)) || loaded(weaponIn(p, 1))));
    if (!hurt && !dry) return;
    b.nextRetreat = now + 2;
    if (random(0, 1) > .3f + .005f * b.skill) return;
    Vec best{}, spot;
    float nearest = 1.e30f;
    for (int i = 0; i < 12; ++i) {
        if (!api.snap(at + facing(heading()) * random(200, 900), {48,48,120}, spot)) continue;
        float d = (spot - at).xy();
        if (d < 150*150 || d >= nearest || (spot - foe).size2() < (at - foe).size2() * .6f) continue;
        if (api.clear(p, eyes(foe), eyes(spot), false) || api.clear(p, eyes(foe), {spot.x, spot.y, spot.z - 20}, false)) continue;
        best = spot;
        nearest = d;
    }
    if (nearest > 1.e29f) return;
    b.nextRetreat = now + 14;
    b.rest = hurt ? random(3, 5) : random(1.4f, 2);
    ++stats.retreats;
    walk(b, c, p, Withdraw, best, p->num(0x2dc) * 1.f);
    if (p->value(0x660) > 500) sprint(b, c, p, true);
}

// Runs from a live grenade that can hurt it, after the time a player needs to notice one.
void Match::dodge(Bot& b, Obj c, Obj p, bool visible) {
    if (!on(Dodge) || now < b.nextDodge || b.dazed || b.toss || p->at<Byte>(0x94) != 1) return;
    Vec at = p->pos(), from{};
    Obj own = c->ptr(0x1d0), bomb = world->ptr(0x470);
    for (int i = 0; i < 64 && bomb; ++i, bomb = bomb->ptr(0x204)) {
        if (!bomb->is("FoxProjectile_GrenadeBase") || bomb->deleted() || bomb->value(0x1dc) < 50) continue;
        Obj by = bomb->ptr(0x278), team = by ? by->ptr(0x1fc) : nullptr;
        float age = now - bomb->value(0xe0), d = (bomb->pos() - at).size2();
        if (by != own && team && team->num(0x1dc) == b.team) continue;
        if (age < .9f - .004f * b.skill || age > 2.1f || d > 900.f*900.f) continue;
        from = bomb->pos() + Vec{0, 0, 20};
        if (api.clear(p, from, eyes(at), false)) break;
    }
    if (!bomb) return;
    b.nextDodge = now + .4f;
    Vec best{}, spot;
    float most = 0, near = root((from - at).size2());
    for (int i = 0; i < 10; ++i) {
        if (!api.snap(at + facing(heading()) * random(250, 800), {48,48,120}, spot)) continue;
        float far = root((spot - from).size2()), way = root((spot - at).xy());
        if (far < near || way < 150 || !api.clear(p, at, spot, false, 24)) continue;
        float score = far - .3f * way + (api.clear(p, from, eyes(spot), false) ? 0 : 900);
        if (score > most) { most = score; best = spot; }
    }
    if (most <= 0) return;
    b.nextDodge = now + 2.5f;
    b.restUntil = 0;
    ++stats.dodges;
    note(NoteDodge, c, 0, best, near);
    Obj action = c->ptr(0x3dc);
    if (visible && action && action->type("FoxAIAction_FightStationary")) {
        stance(b, p, false);
        b.step = best;
        b.stepUntil = b.nextStep = now + root((best - at).xy()) / 450 + .2f;
    } else if (b.phase || b.walkSince) {
        order(b, c, best);
        b.nextOrder = now + 1.6f;
    } else {
        b.rest = .6f;
        walk(b, c, p, Withdraw, best, near);
        if (p->value(0x660) > 300) sprint(b, c, p, true);
    }
}

// The preset's frag hangs on the chest, where the bots' armor has no holster, so the game leaves it out. The right hip is
// free. The game reads the loadout at every spawn, the first one included.
void Match::arm(Obj c) {
    use(teamOf(c));
    if (!on(Grenades) || !log().frag) return;
    Obj kit = c->ptr(0x1d0)->ptr(0x2c4);
    if (kit && kit->is("FoxLoadoutInfo")) kit->at<Byte>(0x7dc + 9) = static_cast<Byte>(log().frag - 1);
}

static Obj grenadeIn(Obj p, const char* kind) {
    Obj bag = p->ptr(0x3cc), item = bag ? bag->ptr(0x1c8) : nullptr;
    for (int i = 0; item && i < 16; ++i, item = item->ptr(0x1c8))
        if (item->is(kind) && loaded(item)) return item;
    return nullptr;
}
int Match::foesNear(Obj c, Vec at, float radius) {
    int count = 0;
    Obj other = world->ptr(0x460);
    for (int i = 0; other && i < 512; ++i, other = other->ptr(0x1d8)) {
        Obj foe = other->ptr(0x1cc);
        if (enemy(c, foe) && (foe->pos() - at).size2() < radius*radius) ++count;
    }
    return count;
}
bool Match::matesNear(Obj c, Obj p, Vec at, float radius) {
    Obj other = world->ptr(0x460);
    for (int i = 0; other && i < 512; ++i, other = other->ptr(0x1d8)) {
        Obj mate = other->ptr(0x1cc);
        if (mate != p && alive(mate) && !enemy(c, mate) && (mate->pos() - at).size2() < radius*radius) return true;
    }
    return false;
}

// The first spot of the route that a corner hides, 500 to 1400 ahead: the entrance of the next area.
bool Match::entrance(Bot& b, Obj p, Vec& to) {
    Vec at = p->pos();
    for (int i = b.routeAt; i < b.routeSize; ++i) {
        Vec spot = {b.route[i].x, b.route[i].y, b.route[i].z + 96};
        float d = (spot - at).xy();
        if (d > 1400.f*1400.f) return false;
        if (d < 500*500 || api.clear(p, eyes(at), eyes(spot), false)) continue;
        to = spot;
        return true;
    }
    return false;
}

// A frag for two or more enemies together and for one that hides. A flash for an area the bot is about to enter, when an
// enemy may wait there or it is the contested middle of the map, and no team mate is in it. Returns the reason.
int Match::tossSpot(Bot& b, Obj c, Obj p, Obj target, bool visible, Vec& to, Obj& bomb) {
    Obj frag = grenadeIn(p, "FoxWeapon_FragGrenade"), flash = grenadeIn(p, "FoxWeapon_FlashGrenade");
    Vec at = p->pos();
    if (frag && target && !visible && b.lastSeen > 0) {
        float gone = now - b.lastSeen;
        to = b.lastKnown + b.lastMove * .4f;
        bomb = frag;
        if (gone > .4f && gone < 2) return 1;
        if (gone < 8 && b.plan == Hunt && foesNear(c, to, 500)) return 2; // it waits where it went out of sight
    }
    if (now < b.hitUntil + 1.5f) return 0;
    if (frag && target && visible && (aside(target, p) > 60 || (target->pos() - at).size2() > 1200.f*1200.f) && foesNear(c, target->pos(), 450) > 1) {
        to = target->pos();
        bomb = frag;
        return 3;
    }
    if (target && visible) return 0;
    Obj cp = b.phase == 1 ? b.point.get() : nullptr;
    if (cp) {
        int foes = foesNear(c, cp->pos(), 450);
        to = cp->pos();
        bomb = foes > 1 && frag ? frag : flash;
        if (foes && bomb) return 4;
    }
    if (!flash || !entrance(b, p, to) || matesNear(c, p, to, 900)) return 0;
    bomb = flash;
    if (foesNear(c, to, 800)) return 5;
    float reach = 0;
    for (int i = 0; i < placeCount; ++i) {
        float d = (places[i].at - middle).xy();
        if (d > reach) reach = d;
    }
    return (to - middle).xy() < .1f * reach && random(0, 1) < .3f ? 6 : 0;
}

constexpr float Fuse = 2.3f; // seconds from the hand to the bang when it throws as soon as the pin is out

// Flies a grenade through the level the way the game does and returns where it goes off. It leaves at 2000, a wall throws
// back 75 % of the speed into it, and every bounce takes 40 %.
Vec Match::fly(Obj p, Vec at, int yaw, int pitch, float fuse) {
    Vec flat = facing(yaw), rise = facing(pitch);
    Vec speed = {flat.x * rise.x * 2000, flat.y * rise.x * 2000, rise.y * 2000};
    float pull = world->value(0x44c) * .8f; // measured: grenades fall slower than pawns
    for (int i = 0; i < 40 && fuse > 0; ++i) {
        float t = fuse < .08f ? fuse : .08f;
        Vec next = at + speed * t, hit, normal;
        next.z += pull * t * t / 2;
        if (!api.trace(p, at, next, 5, hit, normal)) {
            at = next;
            speed.z += pull * t;
            fuse -= t;
            continue;
        }
        float whole = root((next - at).size2()), part = whole < 1 ? 1 : root((hit - at).size2()) / whole;
        speed.z += pull * t * part;
        fuse -= t * part + .002f;
        at = hit + normal;
        float into = speed.x * normal.x + speed.y * normal.y + speed.z * normal.z;
        speed = (speed - normal * (1.75f * into)) * .6f;
        if (normal.z > .7f && speed.size2() < 60*60) break;
    }
    return at;
}

// How far from tossAt this throw goes off, with extra for a bang out of its sight or close to the bot.
float Match::tossMiss(Bot& b, Obj p, Vec hand, int yaw, int pitch, bool frag, Vec& bang) {
    Vec at = p->pos();
    bang = fly(p, hand, yaw, pitch, b.fuse);
    float miss = root((bang - b.tossAt).size2()), own = (bang - at).size2();
    Vec above = {bang.x, bang.y, bang.z + 20};
    if (!api.clear(p, above, b.tossAt, false)) miss += 500;
    if (own < (frag ? 800.f*800.f : 450.f*450.f)) miss += 800;
    else if (!frag && own < 1000.f*1000.f && api.clear(p, above, eyes(at), false)) miss += 200;
    return miss;
}

// Finds the best throw at tossAt from here and returns how far off it is.
float Match::aimToss(Bot& b, Obj p, bool frag) {
    Vec at = p->pos(), line = b.tossAt - at;
    int yaw = yawUnits(line.y, line.x) + b.spin;
    float best = 1.e9f;
    for (int degrees = -40; degrees <= 50; degrees += 9) {
        Vec bang, hand = at + facing(yaw) * 80; // the hand goes up and down with the view
        hand.z += 70 + degrees * 1.5f;
        float miss = tossMiss(b, p, hand, yaw, degrees * 182, frag, bang);
        if (miss >= best) continue;
        best = miss;
        b.tossEnd = bang;
        b.tossYaw = yaw;
        b.tossPitch = degrees * 182;
    }
    b.tossStep = 800;
    return best;
}

// Every frame of the quarter of a second between the release and the moment the grenade leaves the hand along the
// controller's rotation: correct the throw for where the hand really is.
void Match::swing(Bot& b, Obj c, Obj p) {
    Obj bomb = b.bomb.get();
    if (now - b.tossSince > .35f) {
        if (bomb) bomb->num(0xd5c) &= ~0x30; // or it pulls the next pin
        return;
    }
    if (bomb && p->ptr(0x3d0) == bomb) {
        bool frag = bomb->is("FoxWeapon_FragGrenade");
        Vec hand, bang;
        api.send(bomb, Hand, &hand);
        int yaw = b.tossYaw, pitch = b.tossPitch;
        float best = tossMiss(b, p, hand, yaw, pitch, frag, bang);
        b.tossEnd = bang;
        int step = b.tossStep;
        const int tries[4][2] = {{0, step}, {0, -step}, {step, 0}, {-step, 0}};
        for (auto& change : tries) {
            float miss = tossMiss(b, p, hand, yaw + change[0], pitch + change[1], frag, bang);
            if (miss >= best || pitch + change[1] > 11000 || pitch + change[1] < -9000) continue;
            best = miss;
            b.tossEnd = bang;
            b.tossYaw = yaw + change[0];
            b.tossPitch = pitch + change[1];
        }
        if (b.tossYaw == yaw && b.tossPitch == pitch && step > 100) b.tossStep = step / 2;
    }
    c->num(0x60) = b.tossPitch;
    c->num(0x64) = b.tossYaw;
}

// Pin, throw and drawing the gun again take about two seconds. The bot stands still with the pin out.
void Match::toss(Bot& b, Obj c, Obj p, Obj target, bool visible) {
    if (b.toss) {
        Obj bomb = b.bomb.get();
        bool held = bomb && p->ptr(0x3d0) == bomb;
        if (b.toss == 1 && held && !b.pinOut && now - b.tossSince > 1 && (bomb->num(0xd5c) & 4)) b.pinOut = now;
        // Hold it with the pin out, so it goes off where it lands and leaves no time to run. Not under fire.
        bool ready = b.pinOut && (now - b.pinOut >= Fuse - b.fuse || now < b.hitUntil);
        if (b.toss == 1 && held && ready) {
            bool frag = bomb->is("FoxWeapon_FragGrenade");
            b.fuse = Fuse - (now - b.pinOut);
            if (frag && target && visible) b.tossAt = target->pos() + target->at<Vec>(0x134) * .5f;
            aimToss(b, p, frag);
            api.fire(p, false); // letting go of the trigger throws it
            b.toss = 2;
            b.tossSince = now;
            b.restUntil = now + .5f;
            ++stats.tosses;
        } else if ((b.toss == 2 && now - b.tossSince > .5f) || now - b.tossSince > 4 || !bomb) {
            bool thrown = b.toss == 2;
            if (thrown) note(NoteGrenade, c, 1, b.tossEnd, root((b.tossAt - p->pos()).size2()), root((b.tossAt - b.tossEnd).size2()), bomb && bomb->is("FoxWeapon_FragGrenade"));
            b.toss = b.spin = 0;
            if (bomb) bomb->num(0xd5c) &= ~0x30;
            if (Obj gun = weaponIn(p, 0)) equip(b, c, p, gun, 0);
            if (thrown && !visible && !b.walkSince) {
                // Wait here for the bang, about two seconds after the throw, and go in right behind it.
                b.restUntil = now + 1.3f;
                if (target) b.chaseUntil = now + 4;
            }
        }
        return;
    }
    if (!on(Grenades) || now < b.nextToss || busy(p) || now < b.restUntil) return;
    b.nextToss = now + random(.4f, .8f);
    int team = b.team == 1 ? 1 : 0;
    if (b.tosses >= 3 || (now < tossNext[team][0] && now < tossNext[team][1])) return;
    Vec at = p->pos(), to;
    Obj bomb = nullptr;
    int reason = tossSpot(b, c, p, target, visible, to, bomb);
    if (!reason || !bomb) return;
    float distance = root((to - at).size2());
    bool frag = bomb->is("FoxWeapon_FragGrenade");
    if (now < tossNext[team][frag]) return;
    // Both reach 1000 around the bang, the frag with less damage the further away.
    if (distance < (frag ? 750 : 550) || distance > 2000) return;
    if (reason == 6 && now < middleNext[team]) return;
    b.tossAt = to;
    b.fuse = clamp(distance / 1400 + .5f, 1.1f, Fuse);
    b.pinOut = 0;
    if (aimToss(b, p, frag) > (frag ? 400 : 500)) {
        // No throw straight ahead does it. Try off a wall at the side.
        b.spin = static_cast<int>(random(8, 35) * 182) * (random(0, 1) < .5f ? -1 : 1);
        b.nextToss = now + .2f;
        if (++b.aims < 5) return;
        b.aims = b.spin = 0;
        b.nextToss = now + 3;
        note(NoteGrenade, c, 3, to, distance, frag, reason);
        return;
    }
    if (random(0, 1) > .8f) { b.nextToss = now + 3; return; }
    if (b.sprinting) sprint(b, c, p, false);
    if (!visible) b.restUntil = now + 1.8f + Fuse - b.fuse;
    b.toss = 1;
    b.aims = 0;
    ++b.tosses;
    if (reason == 6) middleNext[team] = now + 25;
    b.bomb.set(bomb);
    b.tossSince = now;
    b.nextToss = now + 15;
    tossNext[team][frag] = now + 4;
    bomb->num(0xd5c) |= 0x30; // bQuickThrow, bReadyToThrow: what the game's own AI grenade action sets
    api.send(p->ptr(0x3cc), Equip, &bomb);
    lookAt(b, c, to, 2);
    note(NoteGrenade, c, 0, to, distance, frag, reason);
}
