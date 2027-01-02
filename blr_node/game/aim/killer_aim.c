/* Killer's aim: remembers where every walking player and bot looks, and after a death sends the last seconds of the killer to
 * the player who died, when the killcam of that player has asked for it. Runs on the game thread between two frames: as a job
 * of its own beside Better Bots, or inside a DLL (AIM_IN_DLL). BLR.exe v1.40 only. No C runtime, no imports.
 * Every copy of this file is the same: change one, change all. */

#define AIM_ABI       0x140A1302u
#define AIM_STATE_SIZE 0x4C000u
#define AIM_SEATS     40                   /* controllers */
#define AIM_RING      384u                 /* samples of one: 8.5 s at 45 ticks a second */
#define AIM_STEP      33                   /* ms from one sent sample to the next */
#define AIM_SPAN      6300                 /* ms before the death that are sent */
#define AIM_TAIL      0.20f                /* seconds after it */
#define AIM_TAIL_STOP (-132)               /* ms: that message starts a little before it, for moves that came late */
#define AIM_TEXT      480                  /* characters of one message. At most 494 fit into one packet */
#define AIM_EYE_EVERY 3                    /* the place of the eyes goes with every third sample */

typedef unsigned char Aim8;
typedef unsigned short Aim16;
typedef unsigned int Aim32;

#define AIM_AT(type, base, off) (*(type*)((Aim8*)(base) + (off)))

#ifndef AIM_PROCESS_INTERNAL
#define AIM_PROCESS_INTERNAL 0x00445ef0u     /* UObject::ProcessInternal, which runs a script function */
#endif
#ifndef AIM_ROTATION_OF
#define AIM_ROTATION_OF 0x0045bd80u          /* FVector::Rotation(FRotator*) */
#endif
#ifndef AIM_GLOBAL
#define AIM_GLOBAL(type, va) (*(type*)(va))
#endif
#define AIM_CLOCK AIM_GLOBAL(double, 0x013adbe8)  /* seconds of real time, which the engine reads at the start of a frame */
#define AIM_CLOCK_MAX 16384.0f             /* seconds (4.5 hours) that a float counts in steps of 1 ms */

typedef struct AimSample { float time; Aim16 yaw, pitch; float eye[3]; } AimSample;

typedef struct AimSeat {                   /* a controller and the pawn that it plays */
    void* who;
    void* pawn;
    Aim32 end;                             /* samples so far, the ring holds the last ones */
    float stamp;                           /* of the last move of a player, in the clock of his game */
    float lead;                            /* from that clock to the clock of the server */
    float off[2];                          /* yaw and pitch of a bot against its body */
    float shot;                            /* when it fired last */
    Aim8 flash, bot, there, pad;
    AimSample ring[AIM_RING];
} AimSeat;

typedef struct AimPlayer {                 /* who has asked */
    void* who;
    int asked;
    int deaths;
    int kills;                             /* deaths for which something was sent, the number of the message */
    void* killer;                          /* whose aim right after the death is still to be sent */
    int id;                                /* his PlayerID */
    float died;
    Aim32 seen;
} AimPlayer;

typedef struct AimState {
    Aim32 abi;
    Aim32 on;                              /* 0 stops everything */
    void* ask;                             /* UFunction PlayerController.ServerMutate */
    void* send;                            /* UFunction PlayerController.ClientPlayActorFaceFXAnim */
    Aim8* thunk;                           /* 10 bytes that can be written and run, or 0 when the host sets the hook */
    Aim32 hooked;
    Aim32 stats[4];                        /* asked, deaths, messages, characters */
    Aim32 ticks;
    void* info;
    double start;                          /* AIM_CLOCK at `now` 0 */
    float now;
    AimPlayer players[AIM_SEATS];
    AimSeat seats[AIM_SEATS];
    Aim16 text[AIM_TEXT + 1];
} AimState;

typedef char AimStateFits[sizeof(AimState) <= AIM_STATE_SIZE ? 1 : -1]; /* killer_aim.py reserves that much */

/* ---------- text ---------- */

typedef struct AimText { Aim16* at; int length; int full; } AimText;

/* One number as 1 to 7 characters of 5 bits each, '0' to 'o'. Small numbers of both signs are short. */
static void AimPut(AimText* text, int value) {
    Aim32 rest = value < 0 ? ~((Aim32)value << 1) : (Aim32)value << 1;

    do {
        if (text->length >= AIM_TEXT) {
            text->full = 1;
            return;
        }
        text->at[text->length++] = (Aim16)(48u + (rest & 31u) + (rest > 31u ? 32u : 0u));
        rest >>= 5;
    } while (rest != 0u);
}

static int AimRound(float v) { return (int)(v < 0.0f ? v - 0.5f : v + 0.5f); }
static float AimAbs(float v) { return v < 0.0f ? -v : v; }
static float AimClamp(float v, float low, float high) { return v < low ? low : v > high ? high : v; }

static const AimSample* AimSampleAt(const AimSeat* seat, Aim32 number) { return &seat->ring[number % AIM_RING]; }

/* What the killer saw at a time. `from` is the number of a sample that is not earlier, and moves down. Returns 0 before the first. */
static int AimLook(const AimSeat* seat, float time, Aim32* from, AimSample* out) {
    Aim32 first = seat->end > AIM_RING ? seat->end - AIM_RING : 0u;
    Aim32 n = *from;
    const AimSample* a;
    const AimSample* b;
    float t;
    int i;

    while (n != first && AimSampleAt(seat, n)->time > time) {
        n--;
    }
    a = AimSampleAt(seat, n);
    b = n + 1u != seat->end ? AimSampleAt(seat, n + 1u) : a;
    *from = n;
    *out = *a;
    out->time = time;
    if (a->time > time || b->time - a->time > 0.3f || (a == b && time - a->time > 0.3f)) {
        return 0;
    }
    t = b->time > a->time ? AimClamp((time - a->time) / (b->time - a->time), 0.0f, 1.0f) : 0.0f;
    out->yaw = (Aim16)(a->yaw + AimRound((float)(short)(Aim16)(b->yaw - a->yaw) * t));
    out->pitch = (Aim16)(a->pitch + AimRound((float)(short)(Aim16)(b->pitch - a->pitch) * t));
    for (i = 0; i < 3; i++) {
        out->eye[i] = a->eye[i] + (b->eye[i] - a->eye[i]) * t;
    }
    return 1;
}

/* Writes one message with samples from `ms` after the death backwards to `stop`. Returns how many samples it holds. */
static int AimWrite(const AimSeat* seat, float died, int number, int part, int id, int ms, int stop, int last_flag, AimText* text) {
    AimSample now;
    AimSample old;
    Aim32 from = seat->end - 1u;
    int eye[3];
    int n = 0;
    int i;

    old.yaw = old.pitch = 0;
    text->length = text->full = 0;
    text->at[text->length++] = 'K';
    text->at[text->length++] = '1';
    AimPut(text, number);
    AimPut(text, part);
    AimPut(text, (seat->bot ? 1 : 0) + last_flag);
    AimPut(text, id);
    AimPut(text, AIM_STEP);
    AimPut(text, ms);
    for (; ms >= stop; ms -= AIM_STEP, n++) {
        int before = text->length;
        if (!AimLook(seat, died + (float)ms * 0.001f, &from, &now)) {
            break;
        }
        AimPut(text, n == 0 ? (int)(short)now.yaw : (int)(short)(Aim16)(now.yaw - old.yaw));
        AimPut(text, n == 0 ? (int)(short)now.pitch : (int)(short)(Aim16)(now.pitch - old.pitch));
        if (!seat->bot && n % AIM_EYE_EVERY == 0) {
            for (i = 0; i < 3; i++) {
                int at = AimRound(now.eye[i]);
                AimPut(text, n == 0 ? at : at - eye[i]);
                eye[i] = at;
            }
        }
        if (text->full) {
            text->length = before;
            break;
        }
        old = now;
    }
    return n;
}

/* ---------- game ---------- */

/* The functions of the game take `this` in ecx. That is __fastcall with a second argument that nobody reads. */

#define AIM_VT_PLAYER 0x0128a150u          /* FoxPC */
#define AIM_VT_BOT    0x012aaf30u          /* FoxAIControllerInterface_Idler, all bots that walk */
#define AIM_VT_PAWN   0x01288958u          /* FoxPawn on foot: no Hardsuit, no turret, no depot bot */
#define AIM_CLASS_BOT 0x01497ec8u          /* where the game keeps the class of AIM_VT_BOT */

static int AimIsPawn(void* p) {
    return p && AIM_AT(Aim32, p, 0) == AIM_VT_PAWN && (AIM_AT(Aim32, p, 0xb0) & 8u) == 0u;
}

/* Better Bots gives every bot that it plays a table of its own, so the class counts too. */
static int AimIsBot(void* c) {
    return AIM_AT(Aim32, c, 0) == AIM_VT_BOT || (AIM_AT(void*, c, 0x34) && AIM_AT(void*, c, 0x34) == AIM_GLOBAL(void*, AIM_CLASS_BOT));
}

static void AimCall(void* target, void* function, void* parms) {
    typedef void (__fastcall *Process)(void*, int, Aim32, Aim32, void*);
    Aim32 fn = (Aim32)function ^ AIM_GLOBAL(Aim32*, 0x144f7c4)[AIM_GLOBAL(Aim32, 0x1378e7c)];
    Aim32 args = (Aim32)parms ^ AIM_GLOBAL(Aim32*, 0x144f7c8)[AIM_GLOBAL(Aim32, 0x1378e80)];

    AIM_AT(Process*, target, 0)[0x10c / 4](target, 0, fn, args, (void*)0);
}

static void AimSend(AimState* s, void* pc, AimText* text) {
    struct { void* actor; void* set; Aim16* data; int num, max; void* name[3]; void* sound; void* event; } parms;

    parms.actor = parms.set = parms.sound = parms.event = (void*)0;
    parms.name[0] = parms.name[1] = parms.name[2] = (void*)0;
    text->at[text->length] = 0;
    parms.data = text->at;
    parms.num = parms.max = text->length + 1;
    AimCall(pc, s->send, &parms);
    s->stats[2]++;
    s->stats[3] += (Aim32)text->length;
}

/* The connection of a player on another computer, when it is open. */
static void* AimLine(void* pc) {
    void* line = AIM_AT(void*, pc, 0x370);

    return line && AIM_AT(void*, line, 0x40) == pc && AIM_AT(int, line, 0x64) == 3 && AIM_AT(int, line, 0xc8) >= 512 ? line : (void*)0;
}

static AimSeat* AimSeatOf(AimState* s, void* pawn) {
    int i;

    for (i = 0; i < AIM_SEATS; i++) {
        if (s->seats[i].who && s->seats[i].pawn == pawn && s->seats[i].end > 1u) {
            return &s->seats[i];
        }
    }
    return (AimSeat*)0;
}

static void AimAdd(AimSeat* seat, float time, Aim32 yaw, Aim32 pitch, const float* eye) {
    AimSample* sample;
    int i;

    if (seat->end != 0u && time < AimSampleAt(seat, seat->end - 1u)->time + 0.012f) {
        return;
    }
    sample = &seat->ring[seat->end++ % AIM_RING];
    sample->time = time;
    sample->yaw = (Aim16)yaw;
    sample->pitch = (Aim16)pitch;
    for (i = 0; i < 3; i++) {
        sample->eye[i] = eye[i];
    }
}

static void AimWatchPlayer(AimSeat* seat, void* pc, void* pawn, float now) {
    void* camera = AIM_AT(void*, pc, 0x374);
    float stamp = AIM_AT(float, pc, 0x3f0);
    const float* eye;
    const float* at = &AIM_AT(float, pawn, 0x54);

    if (!camera) {
        return;
    }
    eye = &AIM_AT(float, camera, 0x310);
    if (!(AimAbs(eye[0] - at[0]) < 300.0f && AimAbs(eye[1] - at[1]) < 300.0f && AimAbs(eye[2] - at[2]) < 300.0f)) {
        return;
    }
    if (stamp == seat->stamp && seat->end != 0u && now - AimSampleAt(seat, seat->end - 1u)->time < 0.1f) {
        return;
    }
    if (stamp != seat->stamp) {
        float lead = now - stamp;
        seat->lead = seat->end == 0u || AimAbs(lead - seat->lead) > 0.25f ? lead : seat->lead + (lead - seat->lead) * 0.06f;
        seat->stamp = stamp;
        stamp += seat->lead;
        now = stamp < now + 0.05f ? stamp : now;
    }
    AimAdd(seat, now, AIM_AT(Aim32, camera, 0x320), AIM_AT(Aim32, camera, 0x31c), eye);
}

static void AimWatchBot(AimSeat* seat, void* bot, void* pawn, float now, float dt) {
    typedef float* (__fastcall *ViewPlace)(void*, int, float*, int);
    typedef int* (__fastcall *Rotation)(const float*, int, int*);
    void* target = AIM_AT(void*, bot, 0x400);            /* ActiveTarget, a pawn */
    int body = AIM_AT(int, pawn, 0x64);
    float want[2];
    float eye[3];
    float line[3];
    int turn[3];
    int fires;
    int i;

    if (AIM_AT(Aim8, pawn, 0x207) != seat->flash) {
        seat->flash = AIM_AT(Aim8, pawn, 0x207);
        seat->shot = now;
    }
    fires = now - seat->shot < 0.4f;
    want[0] = fires ? seat->off[0] : 0.0f; /* after the shot that kills there is no target, and the bot does not look away at once */
    want[1] = fires ? seat->off[1] : 0.0f;
    eye[0] = eye[1] = eye[2] = 0.0f;
    if (target && (AIM_AT(Aim32, target, 0xb0) & 8u) == 0u && AIM_AT(int, target, 0x2dc) > 0 &&
        (AIM_AT(void*, pawn, 0x48c) || AIM_AT(void*, pawn, 0x384))) {    /* the game takes the eyes from one of these meshes */
        float off;
        AIM_AT(ViewPlace*, pawn, 0)[0x3fc / 4](pawn, 0, eye, 0);
        for (i = 0; i < 3; i++) {
            line[i] = AIM_AT(float, target, 0x54 + 4 * i) - eye[i];
        }
        ((Rotation)AIM_ROTATION_OF)(line, 0, turn);
        off = (float)(short)(Aim16)(turn[1] - body);
        want[0] = want[1] = 0.0f;
        if (fires || AimAbs(off) < 10923.0f) {
            want[0] = fires ? off : AimClamp(off, -2731.0f, 2731.0f);
            want[1] = AimClamp((float)(short)(Aim16)turn[0], -13653.0f, 13653.0f);
        }
    }
    for (i = 0; i < 2; i++) {
        float most = 32768.0f * dt;        /* 180 degrees a second, and the short way around */
        float way = (float)(short)(Aim16)AimRound(want[i] - seat->off[i]);
        seat->off[i] = seat->end == 0u ? want[i] : (float)(short)(Aim16)AimRound(seat->off[i] + AimClamp(way, -most, most));
    }
    AimAdd(seat, now, (Aim32)(body + AimRound(seat->off[0])), (Aim32)AimRound(seat->off[1]), eye);
}

/* ---------- every frame ---------- */

static AimSeat* AimSit(AimState* s, void* who, void* pawn) {
    AimSeat* seat = (AimSeat*)0;
    int i;

    for (i = 0; i < AIM_SEATS && !(seat && seat->who == who); i++) {
        if (s->seats[i].who == who || (!seat && !s->seats[i].who)) {
            seat = &s->seats[i];
        }
    }
    if (seat && (seat->who != who || seat->pawn != pawn)) {
        seat->who = who;
        seat->pawn = pawn;
        seat->end = 0u;
        seat->shot = -100.0f;
        seat->flash = AIM_AT(Aim8, pawn, 0x207);
    }
    return seat;
}

static AimPlayer* AimPlayerOf(AimState* s, void* who, int add) {
    AimPlayer* player = (AimPlayer*)0;
    int i;

    for (i = 0; i < AIM_SEATS; i++) {
        if (s->players[i].who == who) {
            return &s->players[i];
        }
        if (add && !player && !s->players[i].who) {
            player = &s->players[i];
        }
    }
    if (player) {
        player->who = who;
        player->asked = 0;
        player->deaths = -1;
        player->kills = 0;
        player->killer = (void*)0;
        player->seen = s->ticks;
    }
    return player;
}

static int AimIdOf(void* pawn) {
    void* pri = AIM_AT(void*, pawn, 0x348);

    return pri ? AIM_AT(int, pri, 0x1f8) : -1;
}

static void AimWatchDeath(AimState* s, AimPlayer* player, void* pc, float now) {
    void* pri = AIM_AT(void*, pc, 0x1d0);
    int deaths = pri ? AIM_AT(int, pri, 0x358) : -1;     /* TotalDeaths, also counts when a player goes down */
    int died = player->deaths >= 0 && deaths > player->deaths;
    AimSeat* seat;
    AimText text;
    int ms = 0;
    int part;
    int n;

    player->deaths = deaths;
    text.at = s->text;
    if (died) {
        void* killer = AIM_AT(void*, pc, 0x780);         /* KilledByPawn */
        s->stats[1]++;
        player->killer = (void*)0;
        seat = AimIsPawn(killer) ? AimSeatOf(s, killer) : (AimSeat*)0;
        if (!seat || seat->who == pc || !AimLine(pc)) {
            return;
        }
        player->killer = killer;
        player->id = AimIdOf(killer);
        player->died = now;
        player->kills = (player->kills + 1) & 1023;
        for (part = 0; part < 8 && ms >= -AIM_SPAN; part++, ms -= n * AIM_STEP) {
            n = AimWrite(seat, now, player->kills, part, player->id, ms, -AIM_SPAN, 0, &text);
            if (n == 0) {
                break;
            }
            AimSend(s, pc, &text);
        }
    } else if (player->killer && now - player->died >= AIM_TAIL) {
        seat = AimSeatOf(s, player->killer);
        player->killer = (void*)0;
        ms = AimRound((now - player->died) * 1000.0f);
        if (seat && ms < 600 && AimLine(pc) &&
            AimWrite(seat, player->died, player->kills, 0, player->id, ms, AIM_TAIL_STOP, 2, &text) > 0) {
            AimSend(s, pc, &text);
        }
    }
}

/* Runs in place of PlayerController.ServerMutate, which has no effect in this build. The mod calls it with "K1" in every life. */
static void __fastcall AimAsked(void* pc, AimState* s, void* stack, void* result) {
    typedef void (__fastcall *Process)(void*, int, void*, void*);
    const Aim8* locals = AIM_AT(const Aim8*, stack, 0x1c);

    if (s->on && locals && AIM_AT(Aim32, pc, 0) == AIM_VT_PLAYER) {
        const Aim16* text = AIM_AT(const Aim16*, locals, 0);
        int length = AIM_AT(int, locals, 4);
        if (text && length == 3 && text[0] == 'K' && (text[1] == '0' || text[1] == '1')) {
            AimPlayer* player = AimPlayerOf(s, pc, text[1] == '1');
            if (player) {
                if (!player->asked) {
                    player->deaths = -1;   /* what was before does not count */
                }
                player->asked = text[1] - '0';
                s->stats[0]++;
            }
        }
    }
    ((Process)AIM_PROCESS_INTERNAL)(pc, 0, stack, result);
}

static void AimHook(AimState* s) {
    Aim8* code = s->thunk;

    if (code && s->ask && AIM_AT(Aim32, s->ask, 0xa0) == AIM_PROCESS_INTERNAL) {
        code[0] = 0xba;                    /* mov edx, state */
        AIM_AT(Aim32, code, 1) = (Aim32)s;
        code[5] = 0xe9;                    /* jmp AimAsked */
        AIM_AT(Aim32, code, 6) = (Aim32)&AimAsked - ((Aim32)code + 10u);
        AIM_AT(Aim32, s->ask, 0xa0) = (Aim32)code;
        s->hooked = 1u;
    }
}

static void AimRun(AimState* s) {
    void* world = AIM_GLOBAL(void*, 0x146af90);
    void* level = world ? AIM_AT(void*, world, 0x50) : (void*)0;
    void** actors = level ? AIM_AT(void**, level, 0x3c) : (void**)0;
    void* info = actors && AIM_AT(int, level, 0x40) > 0 ? actors[0] : (void*)0;
    void* c;
    float now;
    float dt;
    int i;
    int n;

    if (s->abi != AIM_ABI || !s->on || !s->send || !info || AIM_GLOBAL(int, 0x13a5394) != 0 || AIM_AT(Aim8, info, 0x418) != 1u) {
        return;
    }
    if (!s->hooked) {
        AimHook(s);
    }
    /* Not WorldInfo.RealTimeSeconds: that is a float and never starts again on a server, so after days it moves in steps. */
    now = (float)(AIM_CLOCK - s->start);
    if (info != s->info || !(now >= s->now && now < AIM_CLOCK_MAX)) {
        for (i = 0; i < AIM_SEATS; i++) {
            s->seats[i].who = s->seats[i].pawn = (void*)0;
            s->players[i].killer = (void*)0;
            s->players[i].deaths = -1;
            if (info != s->info) {
                s->players[i].who = (void*)0;
            }
        }
        s->info = info;
        s->start = AIM_CLOCK;
        s->now = now = 0.0f;
    }
    dt = AimClamp(now - s->now, 0.0f, 0.2f);
    s->now = now;
    s->ticks++;
    for (i = 0; i < AIM_SEATS; i++) {
        s->seats[i].there = 0;
    }
    for (c = AIM_AT(void*, info, 0x460), n = 0; c && n < 128; c = AIM_AT(void*, c, 0x1d8), n++) {
        void* pawn = AIM_AT(void*, c, 0x1cc);
        int bot = AimIsBot(c);
        AimPlayer* player;
        AimSeat* seat;
        if ((AIM_AT(Aim32, c, 0xb0) & 8u) != 0u || (!bot && AIM_AT(Aim32, c, 0) != AIM_VT_PLAYER)) {
            continue;
        }
        if (AimIsPawn(pawn) && AIM_AT(int, pawn, 0x2dc) > 0) {
            seat = AimSit(s, c, pawn);
            if (seat) {
                seat->there = 1;
                seat->bot = (Aim8)bot;
                if (bot) {
                    AimWatchBot(seat, c, pawn, now, dt);
                } else {
                    AimWatchPlayer(seat, c, pawn, now);
                }
            }
        }
        player = bot ? (AimPlayer*)0 : AimPlayerOf(s, c, 0);
        if (player) {
            player->seen = s->ticks;
        }
    }
    for (i = 0; i < AIM_SEATS; i++) {      /* now that everybody's aim of this frame is known */
        AimPlayer* player = &s->players[i];
        if (player->who && player->seen == s->ticks && player->asked) {
            AimWatchDeath(s, player, player->who, now);
        }
    }
    for (i = 0; i < AIM_SEATS; i++) {      /* who left, or is dead for a second */
        AimSeat* seat = &s->seats[i];
        if (seat->who && !seat->there && (seat->end == 0u || now - AimSampleAt(seat, seat->end - 1u)->time > 1.0f)) {
            seat->who = seat->pawn = (void*)0;
        }
        if (s->players[i].seen != s->ticks) {
            s->players[i].who = (void*)0;  /* at once, another player can get the same address */
        }
    }
}

#ifndef AIM_IN_DLL
const int _fltused = 0;
void __cdecl KillerAimTick(AimState* s) { AimRun(s); }
#endif
