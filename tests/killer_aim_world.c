/* Runs the job of blr_node/game/aim/killer_aim.c in a made up world: the addresses, functions and objects of BLR.exe v1.40 that it
 * reads, and players who move, shoot, die and leave. Every object has memory of its own, which is taken away when it is gone, so
 * that a use of it afterwards ends the program. Built and started by test_killer_aim.py, on Windows or with Wine:
 *   i686-w64-mingw32-gcc -O1 -static -Wl,--image-base=0x400000 -Wl,--disable-dynamicbase killer_aim_world.c -o world.exe
 *   world.exe <file with the job for the address 0x30000000> */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define AT(type, object, offset) (*(type*)((BYTE*)(object) + (offset)))
#define JOB ((void*)0x30000000)
#define JOB_SIZE 0x2000
#define STATE_SIZE 0x4C000
#define THUNK_SIZE 0x100
#define ABI 0x140A1302u
#define VT_PLAYER 0x0128a150u
#define VT_BOT 0x012aaf30u
#define VT_PAWN 0x01288958u
#define VT_SUIT 0x012a4258u
#define PROCESS_INTERNAL 0x00445ef0u
#define BOT_CLASS 0x01497ec8u
#define TURN 65536.0
#define HZ 30.0

enum { PAWNS = 64, TEXTS = 512 };

typedef struct Player {
    BYTE* pc;
    BYTE* pawn;
    BYTE* camera;
    BYTE* line;
    BYTE* pri;
    int bot;
    int still;                             /* stays where place() put it, and its body looks along x */
    double phase;
    double sent[64];                       /* moves on their way: the time of the player */
    double due[64];
    int first, last;
} Player;

typedef struct Text {
    void* to;
    double at;
    int length, number, part, flags, id, step, ms, samples, eyes;
    double yaw[256], pitch[256], eye[90][3];
} Text;

typedef void(__thiscall* Native)(void* self, void* stack, void* result);

static BYTE room[0x1200000];               /* the addresses of BLR.exe, so everything else here has to be small */
static Player players[PAWNS];
static int player_count;
static Text* texts;
static int text_count;
static BYTE* info;
static BYTE* state;
static void* actors[1];
static BYTE world[0x200], level[0x100], ask_function[0x100], send_function[0x100], bot_class[0x100], own_table[0x4e0];
static DWORD function_key[1] = { 0x4321u }, parms_key[1] = { 0x1234u };
static double now, engine_start;
static int stock_calls, failures, checks;
static const char* scene;

static void check(int ok, const char* what) {
    checks++;
    if (!ok) {
        failures++;
        printf("FAILED, %s: %s\n", scene, what);
    }
}

/* ---- the game ---- */

static void* object(DWORD vtable, void* at) {
    BYTE* p = (BYTE*)VirtualAlloc(at, 0x1000, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    if (!p) {
        printf("no memory for an object\n");
        exit(2);
    }
    *(DWORD*)p = vtable;
    return p;
}

static void destroy(void* p) { VirtualFree(p, 0, MEM_RELEASE); }

static int* __fastcall rotation(const float* v, int unused, int* out) {
    out[0] = (int)floor(atan2(v[2], sqrt(v[0] * v[0] + v[1] * v[1])) * TURN / 2.0 / 3.14159265358979);
    out[1] = (int)floor(atan2(v[1], v[0]) * TURN / 2.0 / 3.14159265358979);
    out[2] = 0;
    return out;
}

static float* __fastcall view_place(BYTE* pawn, int unused, float* out, int again) {
    out[0] = AT(float, pawn, 0x54);
    out[1] = AT(float, pawn, 0x58);
    out[2] = AT(float, pawn, 0x5c) + 68.0f;
    return out;
}

static void __fastcall process_internal(void* self, int unused, void* stack, void* result) { stock_calls++; }

static int number(const WCHAR** at, int* ok) {
    DWORD v = 0u;
    int shift;
    for (shift = 0; shift < 35; shift += 5) {
        DWORD c = (DWORD)**at - 48u;
        if (c > 63u) {
            break;
        }
        (*at)++;
        v |= (c & 31u) << shift;
        if (c < 32u) {
            return (v & 1u) ? (int)~(v >> 1) : (int)(v >> 1);
        }
    }
    *ok = 0;
    return 0;
}

/* ProcessEvent: takes the text apart as the mod does. */
static void __fastcall process_event(void* self, int unused, DWORD function, DWORD parms, void* result) {
    BYTE* p = (BYTE*)(parms ^ parms_key[0]);
    const WCHAR* at = AT(const WCHAR*, p, 8);
    int num = AT(int, p, 12);
    Text* t = &texts[text_count < TEXTS - 1 ? text_count++ : text_count];
    double yaw = 0.0, pitch = 0.0, eye[3] = { 0.0, 0.0, 0.0 };
    int ok = 1, i, k;

    check((function ^ function_key[0]) == (DWORD)send_function, "the function is ClientPlayActorFaceFXAnim");
    check(AT(DWORD, p, 0) == 0u && AT(DWORD, p, 4) == 0u && AT(int, p, 16) == num, "no actor, no set, num is max");
    for (i = 0x14; i < 0x28; i += 4) {
        check(AT(DWORD, p, i) == 0u, "the other parameters are empty");
    }
    check(num - 1 <= 480 && at[num - 1] == 0 && (int)wcslen(at) == num - 1 && at[0] == 'K' && at[1] == '1', "a whole text");
    memset(t, 0, sizeof(*t));
    t->to = self;
    t->at = now;
    t->length = num - 1;
    at += 2;
    t->number = number(&at, &ok);
    t->part = number(&at, &ok);
    t->flags = number(&at, &ok);
    t->id = number(&at, &ok);
    t->step = number(&at, &ok);
    t->ms = number(&at, &ok);
    for (k = 0; *at && ok && k < 256; k++) {
        yaw += number(&at, &ok);
        pitch += number(&at, &ok);
        t->yaw[k] = yaw;
        t->pitch[k] = pitch;
        if (!(t->flags & 1) && k % 3 == 0) {
            for (i = 0; i < 3; i++) {
                eye[i] += number(&at, &ok);
                t->eye[t->eyes][i] = eye[i];
            }
            t->eyes++;
        }
        t->samples++;
    }
    check(ok && t->samples > 0 && t->step == 33, "every number of the text can be read");
}

static void jump(DWORD at, void* to) {
    *(BYTE*)at = 0xe9;
    *(DWORD*)(at + 1u) = (DWORD)to - (at + 5u);
}

static void build_game(const char* file) {
    static const DWORD areas[][2] = { { 0x00440000u, 0x20000u }, { 0x01280000u, 0x40000u }, { 0x01370000u, 0x130000u } };
    DWORD old;
    DWORD size = 0;
    HANDLE f;
    int i;

    for (i = 0; i < 3; i++) {
        if ((DWORD)room > areas[i][0] || areas[i][0] + areas[i][1] > (DWORD)room + sizeof(room) ||
            !VirtualProtect((void*)areas[i][0], areas[i][1], PAGE_EXECUTE_READWRITE, &old)) {
            printf("the addresses of the game are not free\n");
            exit(2);
        }
    }
    jump(0x0045bd80u, rotation);
    jump(PROCESS_INTERNAL, process_internal);
    AT(void*, VT_PLAYER, 0x10c) = process_event;
    AT(void*, VT_PAWN, 0x3fc) = view_place;
    *(void**)0x0146af90 = world;
    *(DWORD**)0x0144f7c4 = function_key;
    *(void**)BOT_CLASS = bot_class;
    *(DWORD**)0x0144f7c8 = parms_key;
    AT(void*, world, 0x50) = level;
    AT(void*, level, 0x3c) = actors;
    AT(int, level, 0x40) = 1;
    f = CreateFileA(file, GENERIC_READ, FILE_SHARE_READ, 0, OPEN_EXISTING, 0, 0);
    if (VirtualAlloc(JOB, JOB_SIZE, MEM_RESERVE | MEM_COMMIT, PAGE_EXECUTE_READWRITE) != JOB ||
        !ReadFile(f, JOB, JOB_SIZE, &size, 0) || size < 16u) {
        printf("no job\n");
        exit(2);
    }
    CloseHandle(f);
}

/* ---- players ---- */

static double yaw_of(const Player* p, double t) { return 9000.0 * sin(t * 1.3 + p->phase) + 1500.0 * sin(t * 5.1); }
static double pitch_of(const Player* p, double t) { return 1500.0 * sin(t * 0.9 + p->phase); }

static void place_of(const Player* p, double t, double* out) {
    out[0] = 12000.0 + 1500.0 * (double)((p - players) % 8) + 400.0 * sin(t * 0.8 + p->phase);
    out[1] = -3000.0 + 90.0 * (double)(p - players) + 350.0 * sin(t * 1.7);
    out[2] = 512.0;
}

static void new_pawn(Player* p) {
    p->pawn = (BYTE*)object(VT_PAWN, 0);
    AT(int, p->pawn, 0x2dc) = 200;
    AT(void*, p->pawn, 0x348) = p->pri;
    AT(void*, p->pawn, 0x384) = p->pri;    /* a mesh, which only has to be there */
    AT(void*, p->pc, 0x1cc) = p->pawn;
    AT(float, p->pawn, 0x54) = 12000.0f;
}

static Player* join(int bot, void* at) {
    Player* p = &players[player_count++];

    memset(p, 0, sizeof(*p));
    p->bot = bot;
    p->phase = (double)player_count;
    p->pri = (BYTE*)object(0, 0);
    AT(int, p->pri, 0x1f8) = 300 + player_count;
    p->pc = (BYTE*)object(bot ? VT_BOT : VT_PLAYER, at);
    AT(void*, p->pc, 0x34) = bot ? bot_class : world;
    AT(void*, p->pc, 0x1d0) = p->pri;
    AT(void*, p->pc, 0x1d8) = AT(void*, info, 0x460);
    AT(void*, info, 0x460) = p->pc;
    if (!bot) {
        p->camera = (BYTE*)object(0, 0);
        p->line = (BYTE*)object(0, 0);
        AT(void*, p->pc, 0x374) = p->camera;
        AT(void*, p->pc, 0x370) = p->line;
        AT(void*, p->line, 0x40) = p->pc;
        AT(int, p->line, 0x64) = 3;
        AT(int, p->line, 0xc8) = 512;
    }
    new_pawn(p);
    return p;
}

/* Nobody keeps a pointer to an object that the garbage collector has taken. */
static void forget(void* gone) {
    int i;
    for (i = 0; i < player_count; i++) {
        if (players[i].pc) {
            if (AT(void*, players[i].pc, 0x780) == gone) AT(void*, players[i].pc, 0x780) = 0;
            if (AT(void*, players[i].pc, 0x400) == gone) AT(void*, players[i].pc, 0x400) = 0;
            if (AT(void*, players[i].pc, 0x1cc) == gone) AT(void*, players[i].pc, 0x1cc) = 0;
        }
    }
}

static void lose_pawn(Player* p) {
    if (p->pawn) {
        forget(p->pawn);
        destroy(p->pawn);
        p->pawn = 0;
    }
}

static void leave(Player* p) {
    BYTE** at = &AT(BYTE*, info, 0x460);

    lose_pawn(p);
    while (*at && *at != p->pc) {
        at = &AT(BYTE*, *at, 0x1d8);
    }
    *at = AT(BYTE*, p->pc, 0x1d8);
    destroy(p->pc);
    destroy(p->pri);
    if (!p->bot) {
        destroy(p->camera);
        destroy(p->line);
    }
    p->pc = 0;
}

static void request(Player* p, const WCHAR* text) {
    struct { const WCHAR* data; int num, max; } parms;
    BYTE stack[0x40];
    int before = stock_calls;

    parms.data = text;
    parms.num = parms.max = (int)wcslen(text) + 1;
    memset(stack, 0, sizeof(stack));
    AT(void*, stack, 0x1c) = &parms;
    AT(Native, ask_function, 0xa0)(p->pc, stack, 0);
    check(stock_calls == before + 1, "the function of the game runs after every request");
}

static void die(Player* p, Player* killer) {
    AT(int, p->pri, 0x358)++;
    AT(void*, p->pc, 0x780) = killer->pawn;
    AT(int, p->pawn, 0x2dc) = 0;
    AT(void*, p->pc, 0x1cc) = 0;
}

static void spawn(Player* p) {
    lose_pawn(p);
    new_pawn(p);
}

/* ---- time ---- */

static double tick_cost, worst_cost;
static int tick_count;

static void job(void) {
    static LARGE_INTEGER hz;
    LARGE_INTEGER a, b;
    double us;

    if (!hz.QuadPart) {
        QueryPerformanceFrequency(&hz);
    }
    QueryPerformanceCounter(&a);
    ((void(__cdecl*)(void*))JOB)(state);
    QueryPerformanceCounter(&b);
    us = (double)(b.QuadPart - a.QuadPart) * 1e6 / (double)hz.QuadPart;
    tick_cost += us;
    worst_cost = us > worst_cost ? us : worst_cost;
    tick_count++;
}

/* One frame of the server: the moves that have arrived, and then the job. A move takes 50 to 62 ms, and there is one every 22 ms. */
static void move(Player* p) {
    double at[3];
    double next = p->last ? p->sent[(p->last - 1) % 64] + 0.022 : now - 0.07;
    int i;

    if (!p->pc || !p->pawn || AT(void*, p->pc, 0x1cc) != p->pawn || p->still) {
        return;
    }
    if (p->bot) {
        place_of(p, now, at);
        for (i = 0; i < 3; i++) {
            AT(float, p->pawn, 0x54 + 4 * i) = (float)at[i];
        }
        AT(int, p->pawn, 0x64) = (int)yaw_of(p, now);
        return;
    }
    for (; next <= now && p->last - p->first < 60; next += 0.022) {
        p->sent[p->last % 64] = next;
        p->due[p->last % 64] = next + 0.05 + 0.012 * (double)(p->last * 7919 % 100) / 100.0;
        p->last++;
    }
    while (p->first < p->last && p->due[p->first % 64] <= now) {
        double t = p->sent[p->first++ % 64];
        place_of(p, t, at);
        for (i = 0; i < 3; i++) {
            AT(float, p->pawn, 0x54 + 4 * i) = (float)at[i];
            AT(float, p->camera, 0x310 + 4 * i) = (float)floor(at[i] + (i == 2 ? 68.5 : 0.5));
        }
        AT(int, p->camera, 0x31c) = (int)pitch_of(p, t) & 0xffff;
        AT(int, p->camera, 0x320) = (int)yaw_of(p, t) & 0xffff;
        AT(float, p->pc, 0x3f0) = (float)(t + 40.0 + p->phase);      /* the clock of his game */
    }
}

static void place(Player* p, float x, float y, float z) {
    AT(float, p->pawn, 0x54) = x;
    AT(float, p->pawn, 0x58) = y;
    AT(float, p->pawn, 0x5c) = z;
    AT(int, p->pawn, 0x64) = 0;
}

static void tick(void) {
    int i;
    now += 1.0 / HZ;
    *(double*)0x013adbe8 = engine_start + now;
    AT(float, info, 0x3c4) += (float)(1.0 / HZ);
    for (i = 0; i < player_count; i++) {
        move(&players[i]);
    }
    job();
}

static void run(double seconds) {
    int i;
    for (i = 0; i < (int)(seconds * HZ + 0.5); i++) {
        tick();
    }
}

static void new_level(void) {
    info = (BYTE*)object(0, 0);
    info[0x418] = 1;
    actors[0] = info;
}

static void start(const char* name, int humans, int bots) {
    static BYTE* block;
    DWORD* head;
    int i;

    scene = name;
    for (i = 0; i < player_count; i++) {
        if (players[i].pc) {
            leave(&players[i]);
        }
    }
    player_count = text_count = tick_count = 0;
    tick_cost = worst_cost = now = 0.0;
    engine_start = 16777216.0 + 345678.9;  /* that is how the engine counts, here after four days */
    if (block) {
        VirtualFree(block, 0, MEM_RELEASE);
        destroy(info);
    }
    new_level();
    *(int*)0x013a5394 = 0;
    AT(DWORD, ask_function, 0xa0) = PROCESS_INTERNAL;
    /* as killer_aim.py does it: the thunk is right behind the state, and here nothing is behind that page */
    block = (BYTE*)VirtualAlloc(0, STATE_SIZE + 0x2000, MEM_RESERVE, PAGE_NOACCESS);
    state = (BYTE*)VirtualAlloc(block, STATE_SIZE + THUNK_SIZE, MEM_COMMIT, PAGE_EXECUTE_READWRITE);
    head = (DWORD*)state;
    head[0] = ABI;
    head[1] = 1u;
    head[2] = (DWORD)ask_function;
    head[3] = (DWORD)send_function;
    head[4] = (DWORD)state + STATE_SIZE;
    for (i = 0; i < humans; i++) {
        join(0, 0);
    }
    for (i = 0; i < bots; i++) {
        join(1, 0);
    }
    tick();
}

static DWORD stats(int i) { return AT(DWORD, state, 0x18 + 4 * i); }

/* How far the texts of the last death are from what the killer did, in degrees, after the delay that fits best. */
static double error_of(const Text* t, int count, const Player* killer, double died) {
    double best = 1e9, delay;
    for (delay = 0.03; delay < 0.15; delay += 0.001) {
        double sum = 0.0;
        int n = 0, i, k;
        for (i = 0; i < count; i++) {
            for (k = 0; k < t[i].samples; k++) {
                double d = t[i].yaw[k] - yaw_of(killer, died + (t[i].ms - k * 33) * 0.001 - delay);
                d -= TURN * floor(d / TURN + 0.5);
                sum += d * d;
                n++;
            }
        }
        sum = sqrt(sum / n) * 360.0 / TURN;
        best = sum < best ? sum : best;
    }
    return best;
}

static int last_ms(const Text* t) { return t->ms - (t->samples - 1) * t->step; }

static void check_whole(const Text* t, const Player* to, const Player* killer, int death) {
    check(t[0].part == 0 && t[1].part == 1 && t[2].part == 2 && t[3].part == 0 && t[3].flags == 2, "parts 0, 1, 2 and the last text");
    check(t[0].ms == 0 && t[1].ms == last_ms(&t[0]) - 33 && t[2].ms == last_ms(&t[1]) - 33 && last_ms(&t[2]) < -6250, "6.3 seconds");
    check(t[0].at == t[2].at && t[3].at - t[0].at > 0.19 && t[3].at - t[0].at < 0.25, "the last one comes 0.2 s later");
    check(t[0].to == to->pc && t[3].to == to->pc && t[0].id == killer->pri[0x1f8] + 256 * killer->pri[0x1f9], "to whom and of whom");
    check(t[0].number == death && t[3].number == death, "the number of the death");
}

/* ---- scenes ---- */

static void death_by_a_player(void) {
    Player *a, *b;

    start("a death by a player", 3, 2);
    a = &players[0];
    b = &players[1];
    run(1.0);
    check(AT(DWORD, ask_function, 0xa0) == (DWORD)state + STATE_SIZE, "the job sets its hook");
    request(a, L"K1");
    run(8.0);
    check(text_count == 0, "nothing is sent before a death");
    die(a, b);
    run(1.0);
    check(text_count == 4 && stats(0) == 1u && stats(1) == 1u && stats(2) == 4u, "four texts");
    check_whole(texts, a, b, 1);
    check(error_of(texts, 3, b, texts[0].at) < 0.6, "the aim is that of the killer");
    printf("a player: %d %d %d %d characters, %.2f degrees rms\n", texts[0].length, texts[1].length, texts[2].length, texts[3].length,
           error_of(texts, 3, b, texts[0].at));
    spawn(a);
    request(a, L"K1");
    run(7.0);
    die(a, b);
    run(1.0);
    check(text_count == 8, "and four for the next one");
    check_whole(texts + 4, a, b, 2);
    die(b, a);
    run(1.0);
    check(text_count == 8, "a player who has not asked gets nothing");
}

static void death_by_a_bot(int better) {
    Player *a, *b;
    int i;

    start(better ? "a death by a bot of Better Bots" : "a death by a bot", 1, 1);
    a = &players[0];
    b = &players[1];
    if (better) {
        AT(void*, b->pc, 0) = own_table;   /* Better Bots gives its bots a changed copy of the table */
    }
    AT(void*, b->pc, 0x400) = a->pawn;
    request(a, L"K1");
    for (i = 0; i < 8 * (int)HZ; i++) {
        b->pawn[0x207] = (BYTE)(i / 4);    /* fires all the time, so it looks at its target */
        tick();
    }
    die(a, b);
    run(0.5);
    check(text_count == 3 && texts[0].flags == 1 && texts[2].flags == 3 && texts[0].eyes == 0, "three texts without eyes");
    {
        float line[3], *from = &AT(float, b->pawn, 0x54), *to = &AT(float, a->pawn, 0x54);
        int turn[3];
        line[0] = to[0] - from[0];
        line[1] = to[1] - from[1];
        line[2] = to[2] - from[2] - 68.0f;
        rotation(line, 0, turn);
        /* the sample before the death, because then it looks away */
        check(fabs((double)(short)(WORD)((int)texts[0].yaw[1] - turn[1])) < 200.0, "it looks at the player");
        check(fabs(texts[0].pitch[1] - turn[0]) < 50.0, "and down to his middle");
        printf("a bot: %d %d %d characters\n", texts[0].length, texts[1].length, texts[2].length);
    }
    for (i = 0; i < 2; i++) {              /* the target is gone in the same frame, or it is dead */
        int k;
        start("a bot after the shot that kills", 1, 1);
        a = &players[0];
        b = &players[1];
        b->still = a->still = 1;
        place(a, 2000.0f, 350.0f, 512.0f);
        place(b, 0.0f, 0.0f, 1300.0f);
        AT(void*, b->pc, 0x400) = a->pawn;
        request(a, L"K1");
        for (k = 0; k < 30; k++) {
            b->pawn[0x207] = (BYTE)(k / 4);
            tick();
        }
        b->pawn[0x207]++;
        die(a, b);
        if (i) AT(void*, b->pc, 0x400) = 0;
        run(0.5);
        check(text_count == 2 && texts[0].ms == 0 && texts[1].ms > 100, "samples up to the death and after it");
        check(fabs(texts[0].yaw[0] - 1807.0) < 20.0 && fabs(texts[0].pitch[0] + 4162.0) < 20.0, "it looks at the player at the death");
        for (k = 0; k < texts[1].samples; k++) {
            check(fabs(texts[1].yaw[k] - 1807.0) < 20.0 && fabs(texts[1].pitch[k] + 4162.0) < 20.0, "and still looks there after it");
        }
    }
    start("a target that passes behind a bot", 1, 1);
    a = &players[0];
    b = &players[1];
    b->still = a->still = 1;
    place(b, 0.0f, 0.0f, 512.0f);
    place(a, -1000.0f, 176.0f, 512.0f);    /* 170 degrees */
    AT(void*, b->pc, 0x400) = a->pawn;
    request(a, L"K1");
    for (i = 0; i < 60; i++) {
        if (i == 45) {
            place(a, -1000.0f, -176.0f, 512.0f);
        }
        b->pawn[0x207]++;
        tick();
    }
    die(a, b);
    run(0.5);
    for (i = 0; i < 15; i++) {
        check(fabs(texts[0].yaw[i] - 32768.0) < 2000.0 || fabs(texts[0].yaw[i] + 32768.0) < 2000.0, "it turns the short way");
    }
    for (i = 0; i < 2; i++) {              /* beside its way, and nearly on it. It fires only at the end */
        int k;
        start("a bot that walks and has a target", 1, 1);
        a = &players[0];
        b = &players[1];
        b->still = a->still = 1;
        place(b, 0.0f, 0.0f, 1300.0f);
        place(a, 2000.0f, i ? 350.0f : 1500.0f, 512.0f);
        AT(void*, b->pc, 0x400) = a->pawn;
        request(a, L"K1");
        run(2.0);
        b->pawn[0x207]++;
        run(0.3);
        die(a, b);
        run(0.5);
        for (k = 12; k < texts[0].samples - 5; k++) { /* backwards from the death, 33 ms each, without the turn at the start */
            check(texts[0].yaw[k] == 0 && fabs(texts[0].pitch[k] + (i ? 4162.0 : 0.0)) < 20.0, "it looks where it walks");
        }
        check(fabs(texts[0].yaw[0] - (i ? 1807.0 : 6713.0)) < 20.0 && texts[0].pitch[0] < -3000, "and at the player when it fires");
    }
    start("a death by somebody else", 1, 1);
    AT(void*, players[1].pc, 0) = own_table;
    AT(void*, players[1].pc, 0x34) = world;
    request(&players[0], L"K1");
    run(2.0);
    die(&players[0], &players[1]);
    run(0.5);
    check(text_count == 0, "a controller that is neither a player nor a bot that walks is left alone");
    start("a bot whose target is taken away", 1, 2);
    AT(void*, players[1].pc, 0x400) = players[0].pawn;
    AT(void*, players[2].pc, 0x400) = players[0].pawn;
    run(1.0);
    AT(DWORD, players[0].pawn, 0xb0) |= 8u;
    run(0.2);
    lose_pawn(&players[0]);
    run(0.2);
    AT(void*, players[2].pawn, 0x384) = 0; /* no mesh, so no place of its eyes */
    AT(void*, players[2].pc, 0x400) = players[1].pawn;
    AT(DWORD, VT_PAWN, 0x3fc) = 0u;
    AT(void*, players[1].pc, 0x400) = 0;
    run(0.2);
    AT(void*, VT_PAWN, 0x3fc) = view_place;
}

static void everybody_at_once(void) {
    double quiet, busy;
    int i, k, got, good = 1;

    start("32 players die in one tick", 32, 0);
    for (i = 0; i < 32; i++) {
        request(&players[i], L"K1");
    }
    run(10.0);
    quiet = tick_cost / tick_count;
    for (i = 0; i < 32; i++) {
        AT(int, players[i].pri, 0x358)++;
        AT(void*, players[i].pc, 0x780) = players[(i + 5) % 32].pawn;
    }
    for (i = 0; i < 32; i++) {
        AT(int, players[i].pawn, 0x2dc) = 0;
        AT(void*, players[i].pc, 0x1cc) = 0;
    }
    worst_cost = 0.0;
    tick();
    busy = worst_cost;
    check(text_count == 96, "three texts for each of them in that tick");
    run(1.0);
    check(text_count == 128, "and the last one");
    for (i = 0; i < 32; i++) {
        Text mine[4];
        for (k = got = 0; k < text_count; k++) {
            if (texts[k].to == players[i].pc && got < 4) {
                mine[got++] = texts[k];
            }
        }
        check_whole(mine, &players[i], &players[(i + 5) % 32], 1);
        good &= error_of(mine, 3, &players[(i + 5) % 32], mine[0].at) < 0.6;
    }
    check(good, "everybody gets the aim of the own killer");
    printf("32 players: %.2f us a tick, %.0f us when all die at once\n", quiet, busy);
    run(1.5);
    start("more controllers than seats", 20, 40);
    for (i = 0; i < 20; i++) {
        request(&players[i], L"K1");
    }
    run(8.0);
    die(&players[3], &players[4]);
    run(0.5);
    printf("20 players and 40 bots: %.2f us a tick\n", tick_cost / tick_count);
}

static void leaving(void) {
    Player *a, *b, *c;
    void* place;

    start("the killer leaves before the last text", 2, 0);
    a = &players[0];
    b = &players[1];
    request(a, L"K1");
    run(8.0);
    die(a, b);
    tick();
    check(text_count == 3, "three texts at once");
    AT(DWORD, b->pc, 0xb0) |= 8u;          /* bDeleteMe */
    AT(DWORD, b->pawn, 0xb0) |= 8u;
    tick();
    leave(b);
    run(1.5);
    check(text_count == 4 && texts[3].flags == 2, "the last one comes from what is known");

    start("the killer's body is gone at the death", 2, 0);
    request(&players[0], L"K1");
    run(8.0);
    die(&players[0], &players[1]);
    lose_pawn(&players[1]);
    run(1.0);
    check(text_count == 0, "no killer, no text");

    start("the player leaves", 3, 0);
    a = &players[0];
    b = &players[1];
    request(a, L"K1");
    run(8.0);
    die(a, b);
    tick();
    place = a->pc;
    leave(a);
    tick();
    check(text_count == 3, "nothing more for a player who is gone");
    c = join(0, place);
    check(c->pc == place, "the next player gets the same address");
    run(8.0);
    die(c, b);
    run(1.0);
    check(text_count == 3, "and he has not asked");
}

static void levels(void) {
    Player* a;
    BYTE* old;

    start("another level", 2, 1);
    request(&players[0], L"K1");
    run(8.0);
    die(&players[0], &players[1]);
    tick();
    *(void**)0x0146af90 = 0;
    job();
    *(void**)0x0146af90 = world;
    AT(int, level, 0x40) = 0;
    job();
    AT(int, level, 0x40) = 1;
    while (player_count) {
        leave(&players[--player_count]);
    }
    old = info;
    new_level();
    destroy(old);
    a = join(0, 0);
    join(0, 0);
    run(8.0);
    die(a, &players[1]);
    run(1.0);
    check(text_count == 3, "nobody has asked there");
    spawn(a);
    request(a, L"K1");
    run(8.0);
    die(a, &players[1]);
    run(1.0);
    check(text_count == 7, "the next request counts");
    check_whole(texts + 3, a, &players[1], 1);

    start("WorldInfo starts to count again", 2, 0);
    request(&players[0], L"K1");
    run(7.0);
    AT(float, info, 0x3c4) = 0.0f;
    run(1.0);
    die(&players[0], &players[1]);
    run(1.0);
    check(text_count == 4, "that does not matter");
    check_whole(texts, &players[0], &players[1], 1);

    start("the job starts to count again", 2, 0);
    request(&players[0], L"K1");
    run(7.0);
    engine_start += 16384.0 - 8.0;         /* so that it happens one second from now */
    run(3.0);
    die(&players[0], &players[1]);
    run(1.0);
    check(text_count == 2 && last_ms(&texts[0]) < -1800 && last_ms(&texts[0]) > -2100, "what came after it is sent");
    spawn(&players[0]);
    run(7.0);
    die(&players[0], &players[1]);
    run(1.0);
    check(text_count == 6, "and from then on everything");
    check_whole(texts + 2, &players[0], &players[1], 2);
    engine_start -= 100000.0;
    run(7.0);
    spawn(&players[0]);
    run(0.2);
    die(&players[0], &players[1]);
    run(1.0);
    check(text_count == 10, "also when the clock goes back");
}

static void counters(void) {
    Player *a, *b;

    start("TotalDeaths falls", 2, 0);
    a = &players[0];
    b = &players[1];
    AT(int, a->pri, 0x358) = 7;
    request(a, L"K1");
    run(8.0);
    AT(int, a->pri, 0x358) = 0;
    AT(void*, a->pc, 0x780) = b->pawn;
    run(1.0);
    check(text_count == 0, "a new match is no death");
    die(a, b);
    run(1.0);
    check(text_count == 4, "the next one is");

    start("a player stops asking", 2, 0);
    a = &players[0];
    b = &players[1];
    request(a, L"K1");
    run(1.0);
    request(a, L"K0");
    run(7.0);
    die(a, b);
    run(1.0);
    check(text_count == 0, "K0 stops it");
    request(a, L"K1");
    run(1.0);
    check(text_count == 0, "and K1 does not bring an old death");

    start("texts that are no request", 2, 0);
    a = &players[0];
    request(a, L"K2");
    request(a, L"K");
    request(a, L"");
    request(a, L"K1x");
    request(a, L"mutate something");
    run(8.0);
    die(a, &players[1]);
    run(1.0);
    check(text_count == 0 && stats(0) == 0u, "they change nothing");
}

static void floods(void) {
    LARGE_INTEGER a, b, hz;
    int i, k;

    start("1000 requests a second", 2, 0);
    QueryPerformanceFrequency(&hz);
    QueryPerformanceCounter(&a);
    for (i = 0; i < 8 * (int)HZ; i++) {
        for (k = 0; k < 33; k++) {
            request(&players[0], k & 1 ? L"K0" : L"K1");
        }
        tick();
    }
    QueryPerformanceCounter(&b);
    die(&players[0], &players[1]);
    run(1.0);
    check(text_count == 4 && stats(0) == 8u * 30u * 33u, "one answer to one death");
    printf("%u requests: %.2f us each with the ticks between them\n", (unsigned)stats(0),
           (double)(b.QuadPart - a.QuadPart) * 1e6 / (double)hz.QuadPart / (double)stats(0));
}

static void lines(void) {
    int i;
    for (i = 0; i < 5; i++) {
        Player* a;
        start("a line that is not open", 2, 0);
        a = &players[0];
        request(a, L"K1");
        run(8.0);
        if (i == 0) AT(int, a->line, 0x64) = 2;
        if (i == 1) AT(void*, a->pc, 0x370) = 0;
        if (i == 2) AT(void*, a->line, 0x40) = players[1].pc;
        if (i == 3) AT(int, a->line, 0xc8) = 256;
        die(a, &players[1]);
        tick();
        check(text_count == (i == 4 ? 3 : 0), "nothing goes there");
        AT(int, a->line, 0x64) = 1;        /* closes now */
        run(1.0);
        check(text_count == (i == 4 ? 3 : 0), "also not the last text");
    }
}

static void killers(void) {
    Player *a, *b;

    start("killers without an aim", 2, 0);
    a = &players[0];
    b = &players[1];
    request(a, L"K1");
    run(8.0);
    die(a, a);
    run(1.0);
    spawn(a);
    run(1.0);
    *(DWORD*)b->pawn = VT_SUIT;
    die(a, b);
    run(1.0);
    spawn(a);
    run(1.0);
    AT(int, a->pri, 0x358)++;
    AT(void*, a->pc, 0x780) = 0;
    run(1.0);
    check(text_count == 0 && stats(1) == 3u, "himself, a Hardsuit and nobody");

    start("a break in the samples", 2, 0);
    request(&players[0], L"K1");
    run(6.0);
    AT(void*, players[1].pc, 0x1cc) = 0;
    run(0.8);
    AT(void*, players[1].pc, 0x1cc) = players[1].pawn;
    run(2.0);
    die(&players[0], &players[1]);
    run(0.1);
    check(text_count == 1 && last_ms(&texts[0]) < -1800 && last_ms(&texts[0]) > -2100, "what was before it is not sent");
}

static void switched_off(void) {
    int i;
    for (i = 0; i < 4; i++) {
        start("switched off", 2, 0);
        request(&players[0], L"K1");
        run(8.0);
        if (i == 0) AT(DWORD, state, 4) = 0u;
        if (i == 1) AT(DWORD, state, 0) = 1u;
        if (i == 2) info[0x418] = 3;
        if (i == 3) *(int*)0x013a5394 = 1; /* the garbage collector */
        die(&players[0], &players[1]);
        run(1.0);
        check(text_count == 0, "the job does nothing");
    }
    *(int*)0x013a5394 = 0;
}

int main(int argc, char** argv) {
    texts = (Text*)calloc(TEXTS, sizeof(Text));
    build_game(argc > 1 ? argv[1] : "job.bin");
    death_by_a_player();
    death_by_a_bot(0);
    death_by_a_bot(1);
    everybody_at_once();
    leaving();
    levels();
    counters();
    floods();
    lines();
    killers();
    switched_off();
    printf("%d checks, %d failed\n", checks, failures);
    return failures ? 1 : 0;
}
