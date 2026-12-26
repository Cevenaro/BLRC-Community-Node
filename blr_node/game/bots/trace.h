// Ring of fixed-size notes about bot decisions. better_bots.py turns them into text lines.
#pragma once
enum Kind : Byte {
    NoteRound = 1, NoteSpawn, NoteGone, NoteSight, NoteLost, NoteForget, NoteHit, NoteShot, NoteWarn, NoteReady,
    NoteGoal, NoteArrive, NoteGiveUp, NoteNoPath, NoteStuck, NotePacing, NotePlaced, NotePathErrors,
    NoteStep, NoteHold, NoteCrouch, NoteBlocked, NoteReload, NoteWeapon, NoteGrenade, NoteMelee, NotePressure,
    NotePoint, NoteSprint, NoteJump, NoteBehavior, NoteNoise, NoteState, NoteBlind, NoteDodge,
    NoteGuard, NoteHelp
};
struct Note {
    float time;
    Byte kind, code;
    short other;
    int player;
    float a, b;
    short x, y, z, pad;
    int c;
};
static_assert(sizeof(Note) == 32);
constexpr int NoteCount = 2037;
// Page after the state. The node sets everything but written, which the job counts.
struct Span { float reaction, turn, accuracy; };
struct Tuning {
    float range, accuracy, damage, health, reaction, turn, chase, sidestep;
    float close, distant; // distances that bound the three spans
    Span spans[3];        // factors for enemies at close, middle and long range
};
// The settings of one kind of assault bot that players buy. Without features the game's own AI plays it.
struct Profile {
    UInt features, level; // level 0: the one of the server
    Tuning tuning;
    float follow, area, help;
    int reward;
    Array<const wchar_t> gun; // the name of a weapon preset, empty for the gun that the game gives
    Array<const wchar_t> name; // of the bot, character 1 stands for the name of its owner
    UInt unused;
};
struct Log {
    UInt enabled, written, features;
    Tuning tuning;
    UInt rival; // features of team 1 in a comparison match, 0 for the same
    UInt frag;  // place of the frag grenade in the game's gear list plus 1, 0 when unknown
    Profile bought[2]; // MK1 and MK2
    Note notes[NoteCount];
};
static_assert(sizeof(Log) == 65536);
