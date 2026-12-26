// Better Bots, adapted from sokie/blr-enhancements-mod f2bb739102470a4ce588de69a5252ab8599bf7d7.
// See LICENSE. Dedicated v1.40 only. No global script hooks: the existing Node
// game-thread tick owns all observations, behavior orders and per-spawn state.
#include "v140.h"
#include "trace.h"

extern "C" const int _fltused = 0;

static float root(float v) {
    __asm {
        movss xmm0, v
        sqrtss xmm0, xmm0
        movss v, xmm0
    }
    return v;
}
static Vec facing(int yaw) {
    float a = (yaw & 65535) * (6.283185307f / 65536.f), x, y;
    __asm {
        fld a
        fsincos
        fstp x
        fstp y
    }
    return {x, y, 0};
}
static float clamp(float x, float min, float max) { return x < min ? min : x > max ? max : x; }
static int teamOf(Obj c) {
    Obj pri = c->ptr(0x1d0);
    Obj team = pri ? pri->ptr(0x1fc) : nullptr;
    return team ? team->num(0x1dc) : -1;
}
// The behavior that runs a go-to order. The one of the shotgun bots cannot walk: their wander takes the order instead.
static Obj commands(Obj c) {
    Obj set = c->ptr(0x3d4), first = set ? set->list(0x58).get(0) : nullptr;
    return first && first->type("FoxAIAction_GoTo") ? set : nullptr;
}
static bool alive(Obj p) { return p && !p->deleted() && p->num(0x2dc) > 0; }
static bool machine(Obj c) {
    if (c->deleted() || !c->type("FoxAIControllerInterface_Idler") || !(c->num(0x1dc) & 1)) return false;
    Obj pri = c->ptr(0x1d0);
    return pri && !pri->deleted() && pri->is("FoxPRI") && pri->ptr(0x9c) == c &&
           (pri->num(0x200) & (64 | 4 | 256)) == 64;
}
static bool ordinary(Obj c) { return machine(c) && (c->ptr(0x1d0)->num(0x2e4) & 2048); }
// An assault bot from the depot. The game does not count it as a player.
static bool bought(Obj c) {
    if (!machine(c) || ordinary(c)) return false;
    Obj p = c->ptr(0x1cc);
    return p && !p->deleted() && p->is("FoxPawn_DeployablePawnBase");
}
// The pawn of the player who bought this bot, while that player is alive.
static Obj ownerOf(Obj p) {
    Obj pri = p->ptr(0xe44), owner = pri && !pri->deleted() ? pri->ptr(0x9c) : nullptr;
    Obj pawn = owner && !owner->deleted() ? owner->ptr(0x1cc) : nullptr;
    return alive(pawn) ? pawn : nullptr;
}
// The player that a pawn fights for: the buyer of a bot from the depot, else its own player.
static Obj sideOf(Obj p) {
    Obj pri = p->is("FoxPawn_DeployablePawnBase") ? p->ptr(0xe44) : nullptr;
    if (pri && !pri->deleted()) return pri;
    Obj c = p->ptr(0x1e8);
    return c && !c->deleted() ? c->ptr(0x1d0) : nullptr;
}
static bool playing(Obj game) {
    // Exact matching matters: OS derives from TDM, EOTS from CP.
    return game && (game->type("FoxGameMP_TDM") || game->type("FoxGameMP_DM") ||
        game->type("FoxGameMP_CP") || game->type("FoxGameMP_PL") || game->type("FoxGameMP_CTF") ||
        game->type("FoxGameMP_EOTS") || game->type("FoxGameMP_KC") || game->type("FoxGameMP_LTS") ||
        game->type("FoxGameMP_LMS") || game->type("FoxGameMP_CTDM") ||
        game->type("FoxGameMP_SND") || game->type("FoxGameMP_TKOTH"));
}

struct Preset {
    float min, max, faceMin, faceMax;
    int warnings, faceLow, faceHigh;
    float spread;
    float chase;   // seconds a bot goes after an enemy it lost
    float step;    // chance to sidestep instead of standing still between two decisions of a fight
    float turn;    // fastest turn in degrees per second, the game's is 330 from a standing start
    Span close, middle; // slower at close range, where a player has the least time to answer
    float face = 1;     // slower again at close range when the enemy looks at the bot
};
constexpr Preset presets[] = {
    {.40f, .65f, .45f, .75f, 2, 2, 2, 12.f, 2.f, .35f, 200.f, {2.33f,.75f,.85f}, {1.17f,1,1}},
    {.25f, .45f, .25f, .45f, 2, 1, 1, 10.f, 3.5f, .55f, 260.f, {2.4f,.7f,.85f}, {1.14f,1,1}, 1.31f},
    {.18f, .32f, .10f, .20f, 2, 0, 1,  8.f, 4.f, .75f, 320.f, {2.f,.6f,.8f}, {1.3f,.85f,1}, 2.33f},
    {.18f, .32f, .10f, .20f, 2, 0, 1,  6.f, 5.f, .85f, 360.f, {2.f,.6f,.8f}, {1.3f,.85f,1}}
};
enum Feature : UInt {
    Stride = 1, Travel = 2, Sidestep = 4, DuelCrouch = 8, Sprinting = 16, Noise = 32, Relocate = 64, Grenades = 128,
    Knife = 256, Retreat = 512, Swap = 1024, Turning = 2048, Flashed = 4096, Dodge = 8192, DuelJump = 16384
};

struct Change {
    Ref object;
    int offset;
    UInt original, applied;
};
// Why a bot walks.
enum Plan : int { NoPlan, Roam, Hunt, Search, Investigate, Advance, Withdraw, Escort };
struct Bot {
    Ref controller, pawn, target, point, banned, item;
    UInt frame;
    int team, health, warnings, warningSide, lastWarning, aimOffset, used, stage, changes, phase;
    float errorLimit;
    float skill, originalSpread, nextThink, nextDecision, engaged, lastSeen, reaction;
    float lookUntil, hitUntil, stillSince, nextBurst, lastFight;
    float nextNav, offSince, stuckSince, walkSince, walkDistance;
    float nextOrder, phaseSince, until, bannedUntil, sent;
    Vec look, stall, pressureFrom, stuck, walkTo, goal, sentTo, tankAt;
    bool holding, looking, pressure, firing, ordered, defending;
    Ref attacker, gun;
    float gunDamage[2]; // of the bullets and of the knife, before strength()
    int plan, place, past[4], side, failures, trailSize;
    float nextLook, chaseUntil, planSince, planUntil, nextNoise, nextTrail, nextClear, blockedSince, blindUntil;
    float stepUntil, nextStep, nextDuel, sprintSince, turnRate, turnFrom;
    float nextSwap, nextKnife, nextRetreat, rest, restUntil, nextToss, tossSince, nextDodge, fuse, pinOut, nextJump, hopUntil;
    int toss, tosses, tossYaw, tossPitch, spin, tossStep, aims;
    Ref bomb;
    Vec tossAt, tossEnd;
    Vec lastKnown, lastMove, step, trail[16], route[28], routeGoal, routeTo;
    int routeSize, routeAt, legAt, wedges;
    float wedgeSince, legUntil;
    Vec wedgeAt, hopWay;
    Byte moveState, shown;
    bool pathFailed, sprinting, crouched, travels, dazed, rested, jumpStep;
    const Profile* bought; // of an assault bot that a player bought, else null
    int ownerHealth;
    float ownerHit, nextHelp, helpAt;
    Vec home, homeThen; // where the owner is or last was, now and at the start of this walk
    Vec glide;
    float glideUntil;
    float range;
    Change saved[16];
    void reset() {
        auto p = reinterpret_cast<volatile Byte*>(this);
        for (UInt i = 0; i < sizeof(*this); ++i) p[i] = 0;
    }
    void set(Obj o, int offset, UInt bits) {
        if (changes == 16) return;
        Change& ch = saved[changes++];
        ch.object.set(o);
        ch.offset = offset;
        ch.original = o->at<UInt>(offset);
        ch.applied = o->at<UInt>(offset) = bits;
    }
    void tune(Obj o, int offset, float value) { set(o, offset, reinterpret_cast<UInt&>(value)); }
};
struct Stats {
    UInt ticks, spawns, evaluations, sights, hits, warnings, pressure, recoveries;
    UInt moves, placed, captures, escorts, cleanups;
    UInt left, right, paired, reversed, holds, earlyShots, bursts, rated, offMesh, pathErrors, defended;
    UInt rounds, pressureRounds, aimUpdates;
    UInt noPath, goals, arrivals, steps, relocations, pacing, crouches, sprints, noises, broken;
    UInt stabs, retreats, tosses, dodges;
};

struct Match;
struct Rotation { int pitch, yaw, roll; };
// Private copies of only the two stock v1.40 gameplay interfaces. The original
// class tables and shared functions are immutable. Node retains these copies
// for the lifetime of its dedicated process, including after actor teardown.
struct IdlerMethods {
    UInt slots[0x4e0 / 4];
    Match* owner;
    static Rotation* __fastcall aim(Obj c, void*, Rotation* result, Obj item, Vec start);
    static void __fastcall event(Obj c, void*, Array<const wchar_t>* name, Obj by, Obj to, Vec at);
};
// The game's stand-and-fire action, with the bot's own footwork.
struct FightMethods {
    UInt slots[0x198 / 4];
    Match* owner;
    static UInt __fastcall start(Obj action, void*);
    static void __fastcall run(Obj action, void*, float delta);
};
struct MultiplayerMethods {
    UInt slots[261];
    UInt* stock;
    Match* owner;
    Ref instance;
    static float __fastcall rate(Obj g, void*, Obj start, UInt team, Obj c, void* animations);
    // The game asks these three for the strength of its AI. They return 1 in every player-versus-player mode.
    static float __fastcall spread(Obj g, void*);
    static float __fastcall damage(Obj g, void*); // of a bot's shot at a player, not at another bot
};

struct Match {
    UInt abi, requested, active, error;
    Stats stats;
    API api;
    UInt seed, levels;
    Obj world, game, gri, side, tank;
    int round;
    float now, passed;
    Bot bots[32]; // the game allows 16
    IdlerMethods idler;
    FightMethods fighter;
    MultiplayerMethods multiplayer;
    struct Start { Ref actor; bool valid; };
    Start starts[256];
    int startCount;
    struct Place { Vec at; float used[2], closed; int fails; };
    Place places[160];
    int placeCount;
    struct Shot { Vec at; float time; int team; Ref pawn; };
    Shot shots[16];
    struct Human { Ref controller, item; int used, beacon; float since; }; // beacon: the kind of the last one in the hands
    Human humans[16];
    Human* buyer; // whose beacon fires first, of the players who aim one now
    Array<const wchar_t> stockGun;
    bool armed;
    int shotNext;
    struct Snag { Vec at; int hits, vain; }; // vain: hops that did not help here
    Snag snags[24];
    float tossNext[2][2], middleNext[2]; // per team, flash and frag
    Vec middle;

    Ref raised[8]; // bought bots that have their health already
    int raisedNext;
    struct Named { Ref pawn; int kind; } named[16];
    int namedNext;
    Ref scoring;
    int standard; // points for a kill by a bought bot, as the game has them

    Log& log() { return *reinterpret_cast<Log*>(reinterpret_cast<Byte*>(this) + 131072); }
    UInt features; // of the bot this job works on
    const Tuning* tuning;
    const Preset* preset;
    void use(int team, const Profile* bought = nullptr) {
        Log& l = log();
        features = bought ? bought->features : team == 1 && l.rival ? l.rival : l.features;
        tuning = bought ? &bought->tuning : &l.tuning;
        UInt number = bought && bought->level ? bought->level : active;
        preset = &presets[number ? number - 1 : 0];
    }
    bool on(Feature feature) { return (features & feature) != 0; }
    void note(Kind kind, Obj c, int code, Vec at, float a = 0, float b = 0, int extra = 0, Obj other = nullptr) {
        Log& l = log();
        if (!l.enabled) return;
        Note& n = l.notes[l.written % NoteCount];
        n.time = now;
        n.kind = kind;
        n.code = static_cast<Byte>(code);
        n.other = static_cast<short>(playerOf(other));
        n.player = playerOf(c);
        n.a = a;
        n.b = b;
        n.x = static_cast<short>(static_cast<int>(at.x));
        n.y = static_cast<short>(static_cast<int>(at.y));
        n.z = static_cast<short>(static_cast<int>(at.z));
        n.pad = 0;
        n.c = extra;
        ++l.written;
    }
    static int playerOf(Obj c) {
        Obj pri = c ? c->ptr(0x1d0) : nullptr;
        return pri ? pri->num(0x1f8) : -1;
    }
    Bot* find(Obj c) {
        for (auto& b : bots) if (b.controller.address == c) return &b;
        return nullptr;
    }

    float random(float low, float high) {
        seed = seed * 1664525u + 1013904223u;
        return low + (high-low) * static_cast<float>(seed >> 8) / 16777216.f;
    }
    int heading() { // a random yaw
        seed = seed * 1664525u + 1013904223u;
        return static_cast<int>(seed >> 16);
    }
    bool enemy(Obj c, Obj p) {
        if (!alive(p) || p == c->ptr(0x1cc)) return false;
        Obj other = p->ptr(0x1e8);
        if (!other || other == c || other->deleted()) return false;
        if (game->num(0x1c8) & 4) return teamOf(other) != teamOf(c);
        // Without teams, a bot from the depot and its buyer are still on one side.
        Obj mine = c->ptr(0x1cc), mySide = mine ? sideOf(mine) : nullptr;
        return !mySide || mySide != sideOf(p);
    }
    // The game takes about 0.2 s to swap behaviors, and a second order in that time starts the swap again.
    static bool ordered(Bot& b, Obj c) {
        Obj set = commands(c), current = c->ptr(0x3dc);
        if (!b.ordered) return false;
        if (set) return current == set || c->ptr(0x3e0) == set;
        return current && current == c->ptr(0x3d0) && (b.routeSize || (c->at<Vec>(0x444) - b.sentTo).size2() < 1);
    }
    void decide(Obj c) {
        api.call(c, Evaluate);
        ++stats.evaluations;
    }
    // The go-to command cannot end by itself, and the game starts a fight only when it has ended.
    void interrupt(Bot& b, Obj c) {
        Obj action = c->ptr(0x3dc);
        if (action && action->ptr(0x70) == c) {
            int force = 1;
            api.call(action, Abort, &force);
        }
        b.ordered = false;
        decide(c);
    }
    void stopLook(Bot& b, Obj c) {
        if (b.looking) api.call(c, StopLook, &b.look);
        b.looking = false;
    }
    void lookAt(Bot& b, Obj c, Vec dest, float duration) {
        stopLook(b, c);
        struct { Vec dest; int priority; } args = {dest, 10};
        api.call(c, Look, &args);
        b.look = dest;
        b.lookUntil = now + duration;
        b.looking = true;
    }
    void stopPressure(Bot& b, Obj c, Obj p) {
        if (b.firing && p) api.fire(p, false);
        if (b.pressure) stopLook(b, c);
        b.pressure = b.firing = false;
    }
    void release(Bot& b) {
        if (!b.controller.address) return;
        Obj c = b.controller.get();
        if (c && c->at<IdlerMethods*>(0) == &idler)
            c->at<UInt>(0) = 0x012aaf30;
        if (c && !c->deleted()) {
            auto& actions = c->list(0x3c4);
            for (int i = 0; i < actions.count(64); ++i)
                if (Obj a = actions.data[i])
                    if (a->at<FightMethods*>(0) == &fighter) a->at<UInt>(0) = 0x01299830;
        }
        if (c && !c->deleted() && c->type("FoxAIControllerInterface_Idler")) {
            Obj p = b.pawn.get();
            if (p && (p->deleted() || p->ptr(0x1e8) != c || c->ptr(0x1cc) != p)) p = nullptr;
            if (b.holding && p) p->num(0x200) &= ~4096;
            strength(b, nullptr, nullptr);
            c->value(0x3f0) = b.originalSpread;
            if (b.errorLimit > 0 && c->value(0x488) == 1.e30f)
                c->value(0x488) = b.errorLimit;
            for (int i = b.changes; i > 0; --i) {
                Change& ch = b.saved[i-1];
                Obj o = ch.object.get();
                if (o && (o->at<UInt>(ch.offset) == ch.applied || ch.offset == 0x194)) o->at<UInt>(ch.offset) = ch.original;
            }
            if (c->ptr(0xd8) == world) {
                stopPressure(b, c, p);
                stopLook(b, c);
                if (p && b.sprinting) sprint(b, c, p, false);
                if (p && ordered(b, c)) interrupt(b, c);
            }
        }
        ++stats.cleanups;
        note(NoteGone, c, 0, b.stuck);
        b.reset();
    }
    void spawn(Bot& b, Obj c, Obj p) {
        b.controller.set(c);
        b.pawn.set(p);
        b.bought = bought(c) ? profileOf(p) : nullptr;
        // The game's own modifier works on the health without the armor. A bought bot lands with half of its maximum.
        bool raise = p->num(0x2dc) == p->num(0x2e0);
        if (b.bought) {
            raise = true;
            for (auto& r : raised) if (r.get() == p) raise = false;
            if (raise) raised[raisedNext++ & 7].set(p);
        }
        if (tuning->health != 1 && raise) {
            p->num(0x2dc) = static_cast<int>(p->num(0x2dc) * tuning->health);
            p->num(0x2e0) = static_cast<int>(p->num(0x2e0) * tuning->health);
        }
        b.health = p->num(0x2dc);
        b.team = teamOf(c);
        b.skill = random(20, 80);
        b.originalSpread = c->value(0x3f0);
        // The AI watchdog executes inside the controller tick. Hold its lethal
        // threshold out of reach while we handle the original limit next frame.
        b.errorLimit = c->value(0x488);
        if (b.errorLimit > 0) c->value(0x488) = 1.e30f;
        if (c->at<UInt>(0) == 0x012aaf30) c->at<IdlerMethods*>(0) = &idler;
        b.lastSeen = b.lastFight = b.sent = -100;
        b.stuck = b.stall = p->pos();
        b.stuckSince = b.stillSince = now;
        b.nextDecision = now + random(.1f, .5f);
        b.until = now + random(1, 3);
        b.place = -1;
        for (int& past : b.past) past = -1;
        b.side = random(0, 1) < .5f ? -1 : 1;
        b.nextNoise = now + random(1, 3);
        if (b.bought) b.until = now;
        b.home = p->pos();
        ++stats.spawns;
        Obj owner = b.bought ? ownerOf(p) : nullptr;
        float kind = b.bought ? 1.f + static_cast<float>(b.bought - log().bought) : 0;
        note(NoteSpawn, c, b.team, p->pos(), b.skill, kind, p->num(0x2dc), owner ? owner->ptr(0x1e8) : nullptr);
        if (!placeCount) survey(p);

        // Do not edit archetypes or shared action/condition defaults.
        auto& actions = c->list(0x3c4);
        Obj gate = nullptr;
        for (int i = 0; i < actions.count(64); ++i) {
            Obj a = actions.data[i];
            if (a && a->ptr(0x70) == c && a->type("FoxAIAction_ChooseTarget")) gate = a->ptr(0x54);
        }
        bool own = on(Travel) && placeCount && gate && gate->type("FoxAIModifier_TimeGate");
        b.travels = own;
        // This job picks the targets and the walks. Shut the gate of the game's versions, which cut each other short.
        if (own) b.tune(gate, 0x50, 1.e9f);
        if (on(Turning)) b.set(p, 0x194, p->at<UInt>(0x194)); // RotationRate.Yaw, written by turning()
        Obj wander = commands(c) ? nullptr : c->ptr(0x3d0);
        if (own && wander && wander->type("FoxAIAction_Wander")) b.tune(wander, 0x98, 1.e6f); // Duration, 10 s
        b.tune(c, 0x474, 40); // DestinationChangeThreshold: the default of 128 ignores a sidestep
        if (on(Sidestep)) b.tune(c, 0x3f8, 1); // Accuracy.MovementPenalty: the presets were set for bots that stand
        for (int i = 0; i < actions.count(64); ++i) {
            Obj a = actions.data[i];
            if (!a || a->ptr(0x70) != c) continue;
            if (own && !a->type("FoxAIAction_FightStationary") && !a->type("FoxAIAction_ChooseTarget")) {
                b.set(a, 0x54, reinterpret_cast<UInt>(gate));
                continue;
            }
            if (a->type("FoxAIAction_FightStationary")) {
                if (a->at<UInt>(0) == 0x01299830) a->at<FightMethods*>(0) = &fighter;
                auto& parts = a->list(0x58);
                for (int j = 0; j < parts.count(8); ++j) {
                    Obj part = parts.data[j];
                    // The rifle bots crouch before every burst. Crouching is footwork()'s decision.
                    if (part && part->ptr(0x70) == c && part->type("FoxAIAction_ToggleCrouch") && (part->num(0xa0) & 1))
                        b.set(part, 0xa0, part->at<UInt>(0xa0) & ~1u);
                }
                Obj group = a->ptr(0x4c);
                if (!group || group->ptr(0x28) != a || !group->type("FoxAICondition_Group")) continue;
                auto& conditions = group->list(0x44);
                for (int j = 0; j < conditions.count(32); ++j) {
                    Obj test = conditions.data[j];
                    if (test && test->ptr(0x28) == group && test->type("FoxAICondition_TargetRange")) {
                        b.range = test->value(0x48);
                        // 5000 for the rifle bots, 2048 for the shotgun bots, who can draw a submachine gun
                        if (b.range > 3000 || on(Swap)) b.range = tuning->range;
                        b.tune(test, 0x48, b.range);
                    }
                }
            } else if (a->type("FoxAIAction_ChooseTarget")) {
                auto& subs = a->list(0x58);
                for (int j = 0; j < subs.count(32); ++j) {
                    Obj sub = subs.data[j];
                    if (sub && sub->ptr(0x70) == c && sub->type("FoxAIAction_Sleep")) {
                        b.tune(sub, 0x98, .1f);
                        b.tune(sub, 0xbc, .1f);
                    }
                }
            }
        }
    }
    void survey(Obj p);
    int choosePlace(Bot& b, Obj p);
    void walk(Bot& b, Obj c, Obj p, int plan, Vec to, float extra);
    void travel(Bot& b, Obj c, Obj p, Obj target, bool visible);
    bool leash(Bot& b, Obj p, Obj target, bool visible);
    void escort(Bot& b, Obj c, Obj p);
    const Profile* profileOf(Obj p);
    Obj foeOf(Bot& b, Obj c, Obj owner);
    void help(Bot& b, Obj c, Obj p);
    void reward(const Profile* bought);
    void equip();
    void christen(Obj c, Obj p);
    void stride(Bot& b, Obj c, Obj p);
    void takeRoute(Bot& b, Obj c, Vec goal);
    void wedged(Bot& b, Obj c, Obj p);
    Snag& snagged(Vec at);
    bool hop(Bot& b, Obj c, Obj p, Vec to, bool sure);
    bool squeeze(Bot& b, Obj c, Obj p);
    void pacing(Bot& b, Obj c, Obj p);
    void sprint(Bot& b, Obj c, Obj p, bool run);
    void hear(Obj c, Obj p, int spent);
    Obj acquire(Bot& b, Obj c, Obj p);
    void footwork(Bot& b, Obj c, Obj p, Obj target, bool visible);
    bool firingSpot(Obj p, Vec from, Vec to);
    void stance(Bot& b, Obj p, bool crouch);
    void turning(Bot& b, Obj p);
    void equip(Bot& b, Obj c, Obj p, Obj item, float distance);
    void weapons(Bot& b, Obj c, Obj p, Obj target, bool visible);
    void knife(Bot& b, Obj c, Obj p, Obj target, bool visible);
    void retreat(Bot& b, Obj c, Obj p, Obj target, bool visible);
    int tossSpot(Bot& b, Obj c, Obj p, Obj target, bool visible, Vec& to, Obj& bomb);
    int foesNear(Obj c, Vec at, float radius);
    bool matesNear(Obj c, Obj p, Vec at, float radius);
    bool entrance(Bot& b, Obj p, Vec& to);
    Vec fly(Obj p, Vec at, int yaw, int pitch, float fuse);
    float aimToss(Bot& b, Obj p, bool frag);
    float tossMiss(Bot& b, Obj p, Vec hand, int yaw, int pitch, bool frag, Vec& bang);
    void swing(Bot& b, Obj c, Obj p);
    void blinded(Bot& b, Obj c, Obj p);
    void dodge(Bot& b, Obj c, Obj p, bool visible);
    void toss(Bot& b, Obj c, Obj p, Obj target, bool visible);
    static float aside(Obj p, Obj target);
    Span span(float distance);
    void hold(Bot& b, Obj p, float seconds);
    void fight(Bot& b, Obj c, Obj p, Obj target, bool visible);
    void strength(Bot& b, Obj item, Obj target);
    void objectives(Bot& b, Obj c, Obj p, bool visible);
    bool freeSpot(Obj p, Vec center, float near, float far, Vec& out, Obj point = nullptr);
    void recover(Bot& b, Obj c, Obj p, bool visible, bool fresh);
    void order(Bot& b, Obj c, Vec to) {
        Obj wander = commands(c) ? nullptr : c->ptr(0x3d0);
        if (wander && c->ptr(0x3dc) != wander) return; // it listens only while it runs, which is a frame away
        api.go(c, to);
        b.sentTo = to;
        b.pathFailed = false;
        b.sent = now;
        b.ordered = true;
        ++stats.moves;
    }
    void step(Obj c, Obj p) {
        Bot* slot = nullptr;
        for (auto& bot : bots) {
            if (bot.controller.address == c) { slot = &bot; break; }
            if (!slot && !bot.controller.address) slot = &bot;
        }
        if (!slot) return;
        Bot& b = *slot;
        use(teamOf(c), bought(c) ? profileOf(p) : nullptr);
        bool fresh = b.controller.get() != c || b.pawn.get() != p || b.team != teamOf(c);
        if (fresh) { release(b); spawn(b, c, p); }
        b.frame = stats.ticks;
        stride(b, c, p);
        turning(b, p);
        if (b.toss == 2) swing(b, c, p);
        Obj doing = c->ptr(0x3dc);
        int kind = !doing ? 1 : doing == c->ptr(0x3d0) ? 2 : doing == commands(c) ? 3 : 4;
        if (kind != b.shown) {
            Obj part = commands(c) ? commands(c)->list(0x58).get(0) : nullptr;
            note(NoteBehavior, c, kind * 16 + b.shown, p->pos(), now - b.sent, c->value(0x480), part ? part->num(0x3c) | c->at<Byte>(0x47d) << 8 : 0);
            b.shown = static_cast<Byte>(kind);
        }
        // Aiming also runs while tracking an enemy, and LastShotTime is
        // not a round counter. Count actual consumption before changing
        // target, releasing the reaction hold or recognising a fresh fight.
        Obj item = p->ptr(0x3d0);
        if (item && !item->is("FoxWeapon")) item = nullptr;
        int used = item ? item->num(0x4d8) : 0;
        int spent = item && b.item.get() == item && used > b.used ? used - b.used : 0;
        b.item.set(item);
        b.used = used;
        if (spent) {
            stats.rounds += spent;
            hear(c, p, spent);
            if (b.firing) stats.pressureRounds += spent;
            if (b.holding) stats.earlyShots += spent;
            if (b.warnings && b.aimOffset) {
                if (b.aimOffset < 0) ++stats.left; else ++stats.right;
                if (b.lastWarning && (b.lastWarning < 0) != (b.aimOffset < 0)) ++stats.reversed;
                else if (b.lastWarning) ++stats.paired;
                b.lastWarning = b.aimOffset;
                int count = spent < b.warnings ? spent : b.warnings;
                note(NoteWarn, c, count, p->pos(), static_cast<float>(b.aimOffset), 0, 0);
                b.warnings -= count;
                stats.warnings += count;
            }
        }
        if (b.holding && now >= b.reaction && (!on(Turning) || aside(p, b.target.get()) < 15)) {
            p->num(0x200) &= ~4096;
            b.holding = false;
            note(NoteReady, c, b.warnings, p->pos(), b.engaged ? now - b.engaged : 0);
        }
        bool failing = b.errorLimit > 0 && c->value(0x480) >= b.errorLimit;
        // The game's fallback is a random walk. Replace it in the same frame.
        bool lost = b.travels && c->ptr(0x3dc) == c->ptr(0x3d0) && !ordered(b, c);
        if (!fresh && !failing && !lost && now < b.nextThink && p->num(0x2dc) == b.health &&
            c->ptr(0x400) == b.target.address && !spent) return;
        b.nextThink = now + .085f;
        if (b.looking && now >= b.lookUntil) stopLook(b, c);
        if (p->num(0x2dc) < b.health) {
            Obj by = p->ptr(0x3a0);
            Obj attacker = by && !by->deleted() ? by->ptr(0x1cc) : nullptr;
            if (enemy(c, attacker)) {
                b.hitUntil = now + 1;
                b.attacker.set(attacker);
                ++stats.hits;
                note(NoteHit, c, b.health - p->num(0x2dc) > 255 ? 255 : b.health - p->num(0x2dc), p->pos(),
                     root((attacker->pos() - p->pos()).size2()), now - b.lastSeen, attacker != b.target.get(), by);
                if (attacker != b.target.get() || now - b.lastSeen > .2f) {
                    stopPressure(b, c, p);
                    c->at<Obj>(0x400) = attacker;
                    b.chaseUntil = now + preset->chase * tuning->chase;
                    lookAt(b, c, attacker->pos(), 2);
                    if (b.ordered) interrupt(b, c); else decide(c);
                }
            }
        }
        b.health = p->num(0x2dc);
        if (b.bought) help(b, c, p);
        blinded(b, c, p);
        Obj target = b.travels ? acquire(b, c, p) : c->ptr(0x400);
        if (!enemy(c, target)) target = nullptr;
        bool visible = target && now >= b.blindUntil && api.see(c, target);
        fight(b, c, p, target, visible);
        if (b.bought && item) strength(b, item, target);
        footwork(b, c, p, target, visible);
        dodge(b, c, p, visible);
        toss(b, c, p, target, visible);
        weapons(b, c, p, target, visible);
        knife(b, c, p, target, visible);
        retreat(b, c, p, target, visible);
        if (now >= b.nextDecision) {
            if (!ordered(b, c)) decide(c);
            b.nextDecision = now + random(.4f, .6f);
        }
        if (fresh || failing || now >= b.nextNav) {
            recover(b, c, p, visible, fresh);
            b.nextNav = now + random(.32f, .48f);
        }
        if (!b.bought && !b.walkSince && now >= b.nextOrder && (tank || game->type("FoxGameMP_CP"))) {
            objectives(b, c, p, visible);
            b.nextOrder = now + .29f;
        }
        if (b.travels) {
            if (!b.bought) pacing(b, c, p);
            travel(b, c, p, target, visible);
            // A walking bot is slower than a player who runs, and every new order starts at a walk.
            bool run = b.plan == Escort || b.sprinting;
            if (b.bought && run == ((p->num(0x1fc) & 4) != 0)) api.flag(c, Running, run);
        }
    }
    void listen(Obj c);
    void arm(Obj c);
    void tick();
};
static_assert(sizeof(Match) <= 131072);
static_assert(sizeof(Stats) == 41 * 4);

#include "combat.h"
#include "kit.h"
#include "travel.h"
#include "orders.h"

void Match::tick() {
    if (abi != 0x140bb001 || requested > 4) { error = 1; return; }
    Obj w = *reinterpret_cast<Obj*>(0x146af90);
    Obj level = w ? w->ptr(0x50) : nullptr;
    Obj info = level ? level->list(0x3c).get(0) : nullptr;
    bool dedicated = info && info->at<Byte>(0x418) == 1 && *reinterpret_cast<int*>(0x13a5380);
    if (requested != active && requested && !active) {
        error = dedicated ? api.resolve() : 2;
        if (error) return;
        auto stock = reinterpret_cast<UInt*>(0x012aaf30);
        if (stock[0x480/4] != 0x00d2c850 ||
            stock[0x4ac/4] != 0x00d37a60) { error = 51; return; }
        for (int i = 0; i < 0x4e0/4; ++i) idler.slots[i] = stock[i];
        idler.slots[0x480/4] = reinterpret_cast<UInt>(&IdlerMethods::aim);
        idler.slots[0x4ac/4] = reinterpret_cast<UInt>(&IdlerMethods::event);
        idler.owner = this;
        auto stand = reinterpret_cast<UInt*>(0x01299830);
        if (stand[0x134/4] != 0x00d01010 || stand[0x138/4] != 0x00d01100) { error = 53; return; }
        for (int i = 0; i < 0x198/4; ++i) fighter.slots[i] = stand[i];
        fighter.slots[0x134/4] = reinterpret_cast<UInt>(&FightMethods::start);
        fighter.slots[0x138/4] = reinterpret_cast<UInt>(&FightMethods::run);
        fighter.owner = this;
        seed = reinterpret_cast<UInt>(info) ^ reinterpret_cast<UInt>(this) ^ info->at<UInt>(0x3c0);
    }
    Obj g = dedicated ? info->ptr(0x440) : nullptr;
    Obj r = dedicated ? info->ptr(0x414) : nullptr;
    bool multiplayerMode = requested && playing(g) && r && r->is("FoxGRI");
    bool running = multiplayerMode && r->at<Byte>(0x234) == 3 &&
                   !(r->num(0x2c4) & (32 | 64)); // round transition or spawn freeze
    Obj owner = multiplayer.instance.get();
    if (!multiplayerMode || owner != g) {
        if (owner && owner->at<MultiplayerMethods*>(0) == &multiplayer)
            owner->at<UInt*>(0) = multiplayer.stock;
        multiplayer.instance.set(nullptr);
        startCount = 0;
        if (multiplayerMode) {
            auto stock = g->at<UInt*>(0);
            if (stock[0x3b4/4] != 0x00cabd00 || stock[0x3e0/4] != 0x00d00090 || stock[0x3e4/4] != 0x00d00090 ||
                stock[0x3e8/4] != 0x00d00090) { error = 52; return; }
            multiplayer.stock = stock;
            for (int i = 0; i < 261; ++i) multiplayer.slots[i] = stock[i];
            multiplayer.slots[0x3b4/4] = reinterpret_cast<UInt>(&MultiplayerMethods::rate);
            multiplayer.slots[0x3e0/4] = reinterpret_cast<UInt>(&MultiplayerMethods::spread);
            multiplayer.slots[0x3e4/4] = reinterpret_cast<UInt>(&MultiplayerMethods::damage);
            multiplayer.owner = this;
            multiplayer.instance.set(g);
            g->at<MultiplayerMethods*>(0) = &multiplayer;
        }
    }
    int num = running ? r->at<Byte>(0x28c) : 0;
    bool siege = running && g->type("FoxGameMP_PL");
    Obj attack = siege ? g->ptr(0x738) : nullptr;
    Obj scorpion = siege ? g->ptr(0x730) : nullptr;
    UInt stamp = 0;
    if (running) {
        auto& loaded = w->list(0x44);
        for (int i = 0; i < loaded.count(512); ++i)
            stamp = stamp * 31 + reinterpret_cast<UInt>(loaded.data[i]);
    }
    world = info;
    float t = info ? info->value(0x3c0) : 0;
    if (!running || requested != active || game != g || gri != r || round != num ||
        levels != stamp || side != attack || tank != scorpion || t < now) {
        if (game) for (auto& b : bots) release(b);
        if (levels != stamp) {
            startCount = placeCount = 0;
            tossNext[0][0] = tossNext[0][1] = tossNext[1][0] = tossNext[1][1] = middleNext[0] = middleNext[1] = 0;
            for (auto& s : snags) s.hits = 0;
        }
        game = running ? g : nullptr;
        gri = running ? r : nullptr;
        round = num;
        levels = stamp;
        side = attack;
        tank = scorpion;
    }
    active = requested;
    error = 0;
    if (multiplayerMode) {
        Obj c = info->ptr(0x460);
        for (int i = 0; c && i < 512; ++i, c = c->ptr(0x1d8)) if (ordinary(c)) arm(c);
    }
    buyer = nullptr;
    if (!running) { equip(); return; }
    ++stats.ticks;
    passed = clamp(t - now, 0, .1f);
    now = t;
    reward(nullptr);
    Obj c = info->ptr(0x460);
    for (int i = 0; c && i < 512; ++i, c = c->ptr(0x1d8)) {
        Obj p = c->ptr(0x1cc);
        bool mine = bought(c), hired = mine && profileOf(p)->features;
        if (mine) christen(c, p);
        if (!hired && !ordinary(c)) {
            listen(c);
            continue;
        }
        if (hired && !find(c) && (now - p->value(0xe0) < .7f || p->at<Byte>(0x651))) continue; // it is still landing
        if (alive(p) && p == c->ptr(0x388) && p->ptr(0x1e8) == c &&
            (hired || p->is("FoxPawn_ContentBase")) && p->ptr(0xd8) == info) step(c, p);
    }
    equip();
    for (auto& b : bots)
        if (b.controller.address && b.frame != stats.ticks) release(b);
}

extern "C" void __cdecl BetterBotsTick(Match* match) { match->tick(); }
