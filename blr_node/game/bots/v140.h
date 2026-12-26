// Dedicated v1.40 bindings. See project-sdk-library chapters 01-03, 10 and 11.
// Use reflected functions, not v3.02 thunks, global script detours or client hooks.
#pragma once
using Byte = unsigned char;
using Word = unsigned short;
using UInt = unsigned int;
struct Object;
using Obj = Object*;
static_assert(sizeof(Obj) == 4);

struct Vec {
    float x, y, z;
    Vec operator+(Vec p) const { return {x+p.x, y+p.y, z+p.z}; }
    Vec operator-(Vec p) const { return {x-p.x, y-p.y, z-p.z}; }
    Vec operator*(float scale) const { return {x*scale, y*scale, z*scale}; }
    float xy() const { return x*x + y*y; }
    float size2() const { return xy() + z*z; }
};

template<class T> struct Array {
    T* data;
    int size, capacity;
    int count(int limit) const { return data && size > 0 && size <= capacity && size <= limit ? size : 0; }
    T get(int i) const { return i >= 0 && i < count(1000000) ? data[i] : T{}; }
};

inline Array<Obj>& objects() { return *reinterpret_cast<Array<Obj>*>(0x144f7f0); }
inline bool named(int index, const char* text) {
    auto entry = reinterpret_cast<Array<Byte*>*>(0x140d4d8)->get(index);
    if (!entry || (entry[8] & 1)) return false; // all identifiers used here are ANSI
    auto p = entry + 16;
    while (*p && *text && (*p | 32) == (*text | 32)) { ++p; ++text; }
    return !*p && !*text;
}

inline void freeArray(void* data) { reinterpret_cast<void(__cdecl*)(void*)>(0x00426720)(data); }

struct Object {
    template<class T> T& at(int offset) {
        return *reinterpret_cast<T*>(reinterpret_cast<Byte*>(this) + offset);
    }
    Obj ptr(int off) { return at<Obj>(off); }
    int& num(int off) { return at<int>(off); }
    float& value(int off) { return at<float>(off); }
    Array<Obj>& list(int off) { return at<Array<Obj>>(off); }
    Vec pos() { return at<Vec>(0x54); }
    bool name(const char* text) { return named(num(0x2c), text); }
    bool type(const char* text) { return ptr(0x34)->name(text); }
    bool is(const char* text) {
        for (Obj c = ptr(0x34); c; c = c->ptr(0x48))
            if (c->name(text)) return true;
        return false;
    }
    bool deleted() { return (num(0xb0) & 8) != 0; }
};

// Never follow a saved actor address. Look it up by index first and reject reused slots.
struct Ref {
    Obj address;
    int index, number;
    Obj get() const {
        Obj o = objects().get(index);
        return o && o == address && o->num(0x30) == number ? o : nullptr;
    }
    void set(Obj o) {
        address = o;
        index = o ? o->num(0x20) : -1;
        number = o ? o->num(0x30) : 0;
    }
};

// Parameter sizes from the v1.40 reflection dump. Abort / ProcessBehaviorEvent
// are native, so resolve them by owner even when not in the script FuncMap.
enum Event { See, Evaluate, Look, StopLook, Command, Abort, StartFire, StopFire,
             SetLocation, Snap, OnMesh, Inside, Clear, Floor, Running, Sprint, Jump, Crouch, Reload,
             Melee, Equip, Route, Trace, Hand, Rename, EventCount };
struct Binding { const char* owner; const char* name; Word bytes; };
constexpr Binding bindings[] = {
    {"FoxAIControllerInterface", "CanSeePawn", 16},
    {"FoxAIControllerInterface", "EvaluateBehaviors", 0},
    {"FoxAIControllerInterface", "LookAt", 16},
    {"FoxAIControllerInterface", "StopLookAt", 12},
    {"FoxAIControllerInterface", "ProcessBehaviorEvent", 32},
    {"FoxAIHierarchicalAbility", "Abort", 4},
    {"Pawn", "StartFire", 1}, {"Pawn", "StopFire", 1},
    {"Actor", "SetLocation", 16},
    {"NavigationHandle", "StaticGetValidatedAnchorPosition", 40},
    {"NavigationHandle", "FindPylon", 4},
    {"Volume", "EncompassesPoint", 16},
    {"Actor", "FastTrace", 44},
    {"NavigationHandle", "GetAllPolyCentersWithinBounds", 36},
    {"FoxAIControllerInterface", "SetPawnRunning", 4},
    {"FoxPawn", "LocalSetSprint", 4}, {"FoxPawn", "DoJump", 8}, {"FoxPawn", "ToggleCrouch", 4},
    {"FoxPawn", "StartReload", 0}, {"FoxWeapon", "StartMelee", 0},
    {"FoxInventoryManager", "SetCurrentWeapon", 4},
    {"NavigationHandle", "CopyMovePointsFromPathCache", 24},
    {"Actor", "Trace", 108},
    {"FoxWeapon_GrenadeBase", "GetGrenadeTossLocation", 12},
    {"PlayerReplicationInfo", "SetPlayerName", 12}
};
static_assert(sizeof(bindings) / sizeof(*bindings) == EventCount);

struct API {
    Obj functions[EventCount], nav;
    Ref depot; // the preset that the game makes every depot assault bot from
    int resolve() {
        auto& all = objects();
        int count = all.count(1000000);
        for (int i = 0; i < count; ++i) {
            Obj o = all.data[i];
            if (!o || !o->ptr(0x34)) continue;
            if (o->type("NavigationHandle") && o->name("Default__NavigationHandle")) nav = o;
            if (o->type("FoxDataProvider_AIPresets") && o->name("DeployableBot")) depot.set(o);
            if (!o->type("Function") || !o->ptr(0x28)) continue;
            for (int f = 0; f < EventCount; ++f) {
                auto& b = bindings[f];
                if (o->name(b.name) && o->ptr(0x28)->name(b.owner) &&
                    o->ptr(0x28)->type("Class") && o->at<Word>(0x96) == b.bytes)
                    functions[f] = o;
            }
        }
        for (int i = 0; i < EventCount; ++i) if (!functions[i]) return 10 + i;
        return nav ? 0 : 50;
    }
    // Weapon and inventory functions change with the class and the state of the object, so find the current one.
    void send(Obj target, Event event, void* params = nullptr) {
        using FindFunction = Obj(__thiscall*)(Obj, int, int, int);
        Obj base = functions[event];
        invoke(target, reinterpret_cast<FindFunction>(0x488700)(target, base->num(0x2c), base->num(0x30), 0), params);
    }
    void call(Obj target, Event event, void* params = nullptr) { invoke(target, functions[event], params); }
    void invoke(Obj target, Obj function, void* params) {
        // Same ProcessEvent calling convention as Engine.call_event.
        using ProcessEvent = void(__thiscall*)(Obj, UInt, UInt, void*);
        auto process = (*reinterpret_cast<ProcessEvent**>(target))[0x10c / 4];
        auto func = reinterpret_cast<UInt>(function) ^
                    (*reinterpret_cast<UInt**>(0x144f7c4))[*reinterpret_cast<UInt*>(0x1378e7c)];
        auto args = params ? reinterpret_cast<UInt>(params) ^
                    (*reinterpret_cast<UInt**>(0x144f7c8))[*reinterpret_cast<UInt*>(0x1378e80)] : 0;
        // Functions with a fixed native index (SetLocation is 267, FastTrace 548) do nothing here unless it is 0.
        Word index = function->at<Word>(0x88);
        function->at<Word>(0x88) = 0;
        process(target, func, args, nullptr);
        function->at<Word>(0x88) = index;
    }
    bool see(Obj controller, Obj enemy) {
        struct { Obj pawn; int skip, los, result; } p = {enemy, 0, 1, 0};
        call(controller, See, &p);
        return p.result & 1;
    }
    bool snap(Vec at, Vec extent, Vec& result) {
        struct { Vec out, start, extent; int ok; } p = {{}, at, extent, 0};
        call(nav, Snap, &p);
        result = p.out;
        result.z += 98 - extent.z; // it returns the middle of the box on the floor, a pawn's middle is 96 up
        return p.ok & 1;
    }
    // World geometry only. bullet uses the channel of weapon fire, which passes fewer gaps than sight does.
    bool clear(Obj from, Vec start, Vec end, bool bullet, float radius = 0) {
        struct { Vec end, start, extent; int bullet, ok; } p = {end, start, {radius, radius, radius}, bullet, 0};
        call(from, Clear, &p);
        return p.ok & 1;
    }
    // What stops a thrown object of this half size. The walls that only stop players do not.
    bool trace(Obj from, Vec start, Vec end, float radius, Vec& at, Vec& normal) {
        struct { Vec at, normal, end, start; int actors; Vec extent; int hit[7], flags, name[2]; Obj actor; } p =
            {{}, {}, end, start, 0, {radius, radius, radius}, {}, 0, {}, nullptr};
        static_assert(sizeof(p) == 108);
        call(from, Trace, &p);
        at = p.at;
        normal = p.normal;
        if (p.actor && radius > 0 && p.actor->is("BlockingVolume")) return trace(from, start, end, 0, at, normal);
        return p.actor != nullptr;
    }
    void flag(Obj target, Event event, bool on) {
        int value = on;
        send(target, event, &value);
    }
    bool inside(Obj point, Vec pos) {
        auto volume = point->ptr(0x200);
        if (!volume) return (point->pos() - pos).xy() < 150 * 150;
        struct { Vec pos; int ok; } p = {pos, 0};
        call(volume, Inside, &p);
        return p.ok & 1;
    }
    void go(Obj c, Vec dest) {
        const wchar_t* text = L"Command GoTo";
        struct { Array<const wchar_t> name; Obj instigator, recipient; Vec dest; } p =
            {{text, 13, 13}, nullptr, nullptr, dest};
        call(c, Command, &p);
    }
    void fire(Obj pawn, bool on) {
        int mode = 0;
        call(pawn, on ? StartFire : StopFire, &mode);
    }
};
