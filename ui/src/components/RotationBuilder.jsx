import { useMemo, useState } from 'react';
import { ArrowDown, ArrowUp, Check, Pin, Plus, Sparkles, Trash2 } from 'lucide-react';
import { Button, Field, Input, Pill, Segmented, Select, Toggle, cx } from './ui';
import MutatorSettings from './MutatorSettings';

const MAX_MATCHES = 16;

function normalizeCatalog(raw) {
  const rawMaps = raw?.map_catalog || raw?.maps || [];
  const maps = rawMaps.map((m, idx) => (
    typeof m === 'string'
      ? { package: m, name: raw?.map_names?.[m] || m, index: idx, supported_modes: null, category: 'core', filtered: false, note: '' }
      : {
          package: m.package,
          name: m.name || m.package,
          index: m.index ?? idx,
          supported_modes: Array.isArray(m.supported_modes) ? m.supported_modes : null,
          category: m.category || 'core',
          filtered: Boolean(m.filtered),
          note: m.note || '',
          approved: m.approved,   // custom maps only
          reason: m.reason || '',
        }
  ));
  const modes = (raw?.modes || []).map((g, idx) => ({
    value: g.value,
    label: g.label || g.value,
    index: g.index ?? idx,
    default_goal_score: g.default_goal_score ?? 0,
    default_time_limit: g.default_time_limit ?? 10,
    recommended_max_players: g.recommended_max_players ?? 16,
    recommended_bots: g.recommended_bots ?? 0,
    description: g.description || '',
    compatible_map_count: g.compatible_map_count,
  }));
  return {
    maps,
    modes,
    presets: raw?.presets || [],
    playlists: raw?.playlists || [],
    problems: raw?.problems || [],
  };
}

/** Why this server will not be listed, and which map packs the node found but cannot use. */
function CustomMapNotes({ maps, problems }) {
  const names = maps.map((m) => m.name).join(', ');
  return (
    <>
      {maps.length > 0 && (
        <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
          {names} {maps.length === 1 ? 'is' : 'are'} not approved on the web app. This server is not listed in the in-game browser. You can still join it on this PC.
          <ul className="mt-1 text-amber-200/70">
            {maps.filter((m) => m.reason).map((m) => <li key={m.package}>{m.name}: {m.reason}.</li>)}
          </ul>
        </div>
      )}
      {problems.length > 0 && (
        <div className="rounded-lg border border-slate-700 bg-slate-900/60 px-3 py-2 text-xs text-slate-400">
          Map packs this node cannot use:
          <ul className="mt-1">{problems.map((p) => <li key={p}>{p}</li>)}</ul>
        </div>
      )}
    </>
  );
}

function isMapCompatible(mapObj, modeVal) {
  if (!mapObj) return false;
  if (!mapObj.supported_modes) return true;
  return mapObj.supported_modes.includes(modeVal);
}

/** A form without per-match settings. A node that is too old for them does not have the fields at all. */
const plainRotation = (form) => (form.shuffle === undefined ? {} : { shuffle: false, match_mutators: [] });

const PLAYLIST_BOOT_HINTS = {
  Siege: { map: 'Nuken', mode: 'PL' },
  Netwar: { map: 'OffShore', mode: 'EOTS' },
  DOM: { map: 'HeloDeck', mode: 'CP' },
  DOM_Extended: { map: 'HeloDeck', mode: 'CP' },
  KOTH: { map: 'HeloDeck', mode: 'TKOTH' },
  CTF: { map: 'HeloDeck', mode: 'CTF' },
  DM: { map: 'HeloDeck', mode: 'DM' },
  DM_BigMaps: { map: 'Deadlock', mode: 'DM' },
};

export function normalizeRotationSpec(form, rawCatalog) {
  const cat = normalizeCatalog(rawCatalog);
  const byPkg = Object.fromEntries(cat.maps.map((m) => [m.package.toLowerCase(), m]));
  const findMapObj = (name) => byPkg[(name || '').toLowerCase()] || cat.maps.find((m) => m.name.toLowerCase() === (name || '').toLowerCase());
  const compatFor = (modeVal) => cat.maps.filter((m) => isMapCompatible(m, modeVal));

  let maps = (form.maps?.length ? form.maps : [form.map || 'HeloDeck']).filter(Boolean);
  let modes = (form.modes?.length ? form.modes : [form.mode || 'TDM']).filter(Boolean);
  const playlist = (form.playlist || '').trim();

  if (playlist) {
    const g0 = modes[0] || form.mode || 'TDM';
    let m0 = form.map || maps[0] || 'HeloDeck';
    if (!isMapCompatible(findMapObj(m0), g0)) {
      m0 = compatFor(g0)[0]?.package || m0;
    }
    return {
      ...form,
      ...plainRotation(form),
      playlist,
      map: m0,
      mode: g0,
      maps: [m0],
      modes: [g0],
      map_index: 0,
      mode_index: 0,
    };
  }

  // Unique single-mode vs paired queue
  const uniqueModes = [...new Set(modes)];
  const paired = maps.length > 1 && maps.length === modes.length;
  if (uniqueModes.length <= 1 && !paired) {
    const g0 = uniqueModes[0] || form.mode || 'TDM';
    let validMaps = maps.filter((m) => isMapCompatible(findMapObj(m), g0));
    if (!validMaps.length) {
      const fallback = compatFor(g0).filter((m) => !m.filtered);
      validMaps = [(fallback[0] || compatFor(g0)[0])?.package || 'HeloDeck'];
    }
    const pinned = validMaps.includes(form.map) ? form.map : validMaps[0];
    return {
      ...form,
      ...plainRotation(form),
      playlist: '',
      maps: validMaps,
      modes: [g0],
      map: pinned,
      mode: g0,
      map_index: Math.max(0, validMaps.indexOf(pinned)),
      mode_index: 0,
    };
  }

  // Paired queue: ensure equal length and valid pairs
  const len = Math.min(MAX_MATCHES, Math.max(maps.length, modes.length));
  const qMaps = [];
  const qModes = [];
  for (let i = 0; i < len; i += 1) {
    const g = modes[i % modes.length];
    let m = maps[i % maps.length];
    if (!isMapCompatible(findMapObj(m), g)) {
      const fallback = compatFor(g).filter((x) => !x.filtered);
      m = (fallback[0] || compatFor(g)[0])?.package || m;
    }
    qMaps.push(m);
    qModes.push(g);
  }
  const activeIdx = Math.min(Math.max(0, Number(form.map_index ?? 0)), qMaps.length - 1);
  return {
    ...form,
    ...(form.shuffle !== undefined && {
      shuffle: form.shuffle, match_mutators: form.match_mutators?.length === len ? form.match_mutators : [],
    }),
    playlist: '',
    maps: qMaps,
    modes: qModes,
    map: qMaps[activeIdx],
    mode: qModes[activeIdx],
    map_index: activeIdx,
    mode_index: activeIdx,
    repeat_modes: form.repeat_maps !== false,
  };
}

/** `library`: controls for saved playlists, shown above the matches of a custom playlist. */
export default function RotationBuilder({ form, onChange, catalog: rawCatalog, disabled = false, compact = false, library = null }) {
  const cat = useMemo(() => normalizeCatalog(rawCatalog), [rawCatalog]);
  const byPkg = useMemo(
    () => Object.fromEntries(cat.maps.map((m) => [m.package.toLowerCase(), m])),
    [cat.maps],
  );
  const findMapObj = (name) => byPkg[(name || '').toLowerCase()] || cat.maps.find((m) => m.name.toLowerCase() === (name || '').toLowerCase());

  const initialTab = form.playlist
    ? 'playlist'
    : (new Set(form.modes || []).size > 1 || ((form.modes?.length || 0) > 1 && form.modes.length === form.maps?.length) ? 'queue' : 'single');
  const [tab, setTab] = useState(initialTab);
  const [showVariants, setShowVariants] = useState(() => (
    (form.maps || []).some((m) => findMapObj(m)?.filtered)
  ));

  const patch = (updates) => onChange({ ...form, ...updates });
  const perMatch = form.shuffle !== undefined;

  const activeSingleMode = (form.modes?.[0] || form.mode || 'TDM');
  const currentModeMeta = cat.modes.find((g) => g.value === activeSingleMode) || cat.modes[0];

  const compatibleMaps = useMemo(
    () => cat.maps.filter((m) => isMapCompatible(m, activeSingleMode)),
    [cat.maps, activeSingleMode],
  );
  const incompatibleMaps = useMemo(
    () => cat.maps.filter((m) => !isMapCompatible(m, activeSingleMode)),
    [cat.maps, activeSingleMode],
  );

  const visibleCompatibleMaps = useMemo(() => {
    const core = compatibleMaps.filter((m) => !m.filtered);
    if (showVariants || core.length === 0 || activeSingleMode === 'CTDM') return compatibleMaps;
    // Keep any already-selected filtered map visible so nothing is hidden while checked
    const selectedSet = new Set(form.maps || []);
    return compatibleMaps.filter((m) => !m.filtered || selectedSet.has(m.package));
  }, [compatibleMaps, showVariants, activeSingleMode, form.maps]);

  const switchTab = (nextTab) => {
    setTab(nextTab);
    if (disabled) return;
    if (nextTab === 'single') {
      const g0 = form.mode || form.modes?.[0] || 'TDM';
      const compat = cat.maps.filter((m) => isMapCompatible(m, g0));
      const valid = (form.maps || []).filter((p) => isMapCompatible(findMapObj(p), g0));
      const maps = valid.length ? [...new Set(valid)] : [(compat.find((m) => !m.filtered) || compat[0])?.package || 'HeloDeck'];
      const map = maps.includes(form.map) ? form.map : maps[0];
      patch({ playlist: '', mode: g0, modes: [g0], maps, map, map_index: Math.max(0, maps.indexOf(map)), mode_index: 0 });
    } else if (nextTab === 'queue') {
      const srcMaps = form.maps?.length ? form.maps : [form.map || 'HeloDeck'];
      const srcModes = form.modes?.length ? form.modes : [form.mode || 'TDM'];
      const len = Math.min(MAX_MATCHES, Math.max(srcMaps.length, srcModes.length, 2));
      const qMaps = [];
      const qModes = [];
      for (let i = 0; i < len; i += 1) {
        const g = srcModes[i % srcModes.length];
        let m = srcMaps[i % srcMaps.length];
        if (!isMapCompatible(findMapObj(m), g)) {
          const compat = cat.maps.filter((x) => isMapCompatible(x, g));
          m = (compat.find((x) => !x.filtered) || compat[0])?.package || m;
        }
        qMaps.push(m);
        qModes.push(g);
      }
      patch({
        playlist: '',
        maps: qMaps,
        modes: qModes,
        map: qMaps[0],
        mode: qModes[0],
        map_index: 0,
        mode_index: 0,
        repeat_modes: form.repeat_maps !== false,
      });
    } else if (nextTab === 'playlist') {
      const pl = form.playlist || cat.playlists[0] || 'TDM';
      const hint = PLAYLIST_BOOT_HINTS[pl] || { map: 'HeloDeck', mode: 'TDM' };
      patch({ playlist: pl, map: hint.map, mode: hint.mode, maps: [hint.map], modes: [hint.mode], map_index: 0, mode_index: 0 });
    }
  };

  const selectSingleMode = (modeVal) => {
    if (disabled) return;
    const modeObj = cat.modes.find((g) => g.value === modeVal);
    const compat = cat.maps.filter((m) => isMapCompatible(m, modeVal));
    const kept = (form.maps || []).filter((p) => isMapCompatible(findMapObj(p), modeVal));
    let nextMaps = kept;
    if (!nextMaps.length) {
      const defaults = modeVal === 'CTDM' ? compat : compat.filter((m) => !m.filtered && m.category !== 'custom');
      nextMaps = (defaults.length ? defaults : compat).map((m) => m.package);
    }
    const nextMap = nextMaps.includes(form.map) ? form.map : nextMaps[0];
    const extra = {};
    if (modeVal === 'OS') {
      extra.max_players = 4;
      extra.bots = 0;
    } else if (form.max_players === 4 && activeSingleMode === 'OS' && modeObj?.recommended_max_players) {
      extra.max_players = modeObj.recommended_max_players;
    }
    patch({
      ...extra,
      playlist: '',
      mode: modeVal,
      modes: [modeVal],
      maps: nextMaps,
      map: nextMap,
      map_index: Math.max(0, nextMaps.indexOf(nextMap)),
      mode_index: 0,
    });
  };

  const toggleSingleMap = (pkg) => {
    if (disabled) return;
    const cur = form.maps || [];
    const exists = cur.includes(pkg);
    if (exists && cur.length <= 1) return; // keep at least 1 map
    const nextMaps = exists ? cur.filter((x) => x !== pkg) : [...cur, pkg];
    const nextMap = nextMaps.includes(form.map) ? form.map : nextMaps[0];
    patch({
      maps: nextMaps,
      modes: [activeSingleMode],
      map: nextMap,
      mode: activeSingleMode,
      map_index: Math.max(0, nextMaps.indexOf(nextMap)),
      mode_index: 0,
    });
  };

  const pinSingleMap = (pkg, e) => {
    e.stopPropagation();
    if (disabled) return;
    const cur = form.maps?.includes(pkg) ? form.maps : [pkg, ...(form.maps || [])];
    patch({
      maps: cur,
      modes: [activeSingleMode],
      map: pkg,
      mode: activeSingleMode,
      map_index: Math.max(0, cur.indexOf(pkg)),
      mode_index: 0,
    });
  };

  const applyPreset = (preset) => {
    if (disabled) return;
    if (preset.kind === 'queue') {
      setTab('queue');
      patch({
        ...plainRotation(form),
        playlist: '',
        maps: [...preset.maps],
        modes: [...preset.modes],
        map: preset.maps[0],
        mode: preset.modes[0],
        map_index: 0,
        mode_index: 0,
        repeat_maps: true,
        repeat_modes: true,
        max_players: preset.max_players ?? form.max_players,
        bots: preset.bots ?? form.bots,
      });
    } else {
      setTab('single');
      if (preset.maps.some((p) => findMapObj(p)?.filtered)) setShowVariants(true);
      patch({
        playlist: '',
        mode: preset.mode,
        modes: [preset.mode],
        maps: [...preset.maps],
        map: preset.maps[0],
        map_index: 0,
        mode_index: 0,
        repeat_maps: true,
        repeat_modes: true,
        max_players: preset.max_players ?? form.max_players,
        bots: preset.bots ?? form.bots,
      });
    }
  };

  // Custom playlist helpers
  const queueSteps = useMemo(() => {
    const mList = form.maps?.length ? form.maps : [form.map || 'HeloDeck'];
    const gList = form.modes?.length ? form.modes : [form.mode || 'TDM'];
    const len = Math.max(mList.length, gList.length);
    return Array.from({ length: len }, (_, i) => ({
      map: mList[i % mList.length],
      mode: gList[i % gList.length],
      mutators: form.match_mutators?.[i] ?? null,
    }));
  }, [form.maps, form.modes, form.map, form.mode, form.match_mutators]);

  // The node decides where a running playlist is, so the form always names the first match.
  const commitQueue = (steps) => {
    const idx = 0;
    patch({
      ...(perMatch && { match_mutators: steps.some((s) => s.mutators) ? steps.map((s) => s.mutators) : [] }),
      playlist: '',
      maps: steps.map((s) => s.map),
      modes: steps.map((s) => s.mode),
      map: steps[idx].map,
      mode: steps[idx].mode,
      map_index: idx,
      mode_index: idx,
      repeat_modes: form.repeat_maps !== false,
    });
  };

  const updateQueueRow = (idx, key, val) => {
    const next = queueSteps.map((s, i) => {
      if (i !== idx) return s;
      if (key === 'mode') {
        const compat = cat.maps.filter((m) => isMapCompatible(m, val));
        const validMap = isMapCompatible(findMapObj(s.map), val)
          ? s.map
          : ((compat.find((m) => !m.filtered) || compat[0])?.package || s.map);
        return { ...s, mode: val, map: validMap };
      }
      return { ...s, [key]: val };
    });
    commitQueue(next);
  };

  const moveQueueRow = (idx, dir) => {
    const target = idx + dir;
    if (target < 0 || target >= queueSteps.length) return;
    const next = [...queueSteps];
    [next[idx], next[target]] = [next[target], next[idx]];
    commitQueue(next);
  };

  const addQueueRow = () => {
    if (queueSteps.length >= MAX_MATCHES) return;
    const last = queueSteps[queueSteps.length - 1] || { mode: 'TDM', map: 'HeloDeck' };
    const compat = cat.maps.filter((m) => isMapCompatible(m, last.mode) && !m.filtered);
    const nextMap = compat.find((m) => m.package !== last.map)?.package || compat[0]?.package || last.map;
    commitQueue([...queueSteps, { mode: last.mode, map: nextMap, mutators: null }]);
  };

  const removeQueueRow = (idx) => {
    if (queueSteps.length <= 2) return;
    commitQueue(queueSteps.filter((_, i) => i !== idx));
  };

  const unapprovedMaps = [...new Set(form.maps || [])].map(findMapObj).filter((m) => m?.approved === false);

  const mapTile = (m) => {
    const selected = (form.maps || []).includes(m.package);
    const isNext = selected && form.map === m.package;
    return (
      <div
        key={m.package}
        role="button"
        tabIndex={0}
        onClick={() => toggleSingleMap(m.package)}
        onKeyDown={(e) => (e.key === 'Enter' || e.key === ' ') && toggleSingleMap(m.package)}
        title={[m.note || m.package, m.reason].filter(Boolean).join('. ')}
        className={cx(
          'flex cursor-pointer items-center justify-between gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs transition select-none',
          selected
            ? 'border-emerald-500/60 bg-emerald-500/10 text-slate-100'
            : 'border-slate-800 bg-slate-900/50 text-slate-400 hover:border-slate-700 hover:text-slate-200',
          disabled && 'pointer-events-none opacity-50',
        )}
      >
        <div className="flex min-w-0 items-center gap-2">
          <span className={cx(
            'flex h-4 w-4 shrink-0 items-center justify-center rounded border',
            selected ? 'border-emerald-400 bg-emerald-500 text-slate-950' : 'border-slate-600 bg-slate-950',
          )}>
            {selected && <Check size={11} strokeWidth={3} />}
          </span>
          <span className="truncate font-medium">{m.name}</span>
          {m.category === 'competitive' && <Pill color="sky" className="px-1.5 py-0 text-[10px]">4v4</Pill>}
          {m.category === 'variant' && <Pill color="amber" className="px-1.5 py-0 text-[10px]">Variant</Pill>}
          {m.category === 'custom' && (m.approved
            ? <Pill color="green" className="shrink-0 px-1.5 py-0 text-[10px]">Approved</Pill>
            : <Pill color="amber" className="shrink-0 px-1.5 py-0 text-[10px]">This PC only</Pill>)}
          {m.filtered && m.category === 'coop' && <Pill color="amber" className="px-1.5 py-0 text-[10px]">Dev</Pill>}
        </div>
        {selected && (
          <button
            type="button"
            onClick={(e) => pinSingleMap(m.package, e)}
            title={isNext ? 'Streams first / next' : 'Click to stream this map next'}
            className={cx(
              'shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold transition',
              isNext
                ? 'bg-emerald-500 text-slate-950'
                : 'bg-slate-800 text-slate-400 hover:bg-slate-700 hover:text-slate-100',
            )}
          >
            {isNext ? 'Next' : <Pin size={10} />}
          </button>
        )}
      </div>
    );
  };

  return (
    <div className="space-y-3 rounded-xl border border-slate-800 bg-slate-950/50 p-3.5">
      {cat.presets.length > 0 && !compact && (
        <div className="space-y-1.5">
          <div className="flex items-center gap-1.5 text-xs font-medium text-slate-400">
            <Sparkles size={13} className="text-emerald-400" /> Quick rotation presets
          </div>
          <div className="flex flex-wrap gap-1.5">
            {cat.presets.map((p) => (
              <button
                key={p.id}
                type="button"
                disabled={disabled}
                onClick={() => applyPreset(p)}
                className="rounded-lg border border-slate-800 bg-slate-900 px-2.5 py-1 text-xs text-slate-300 transition hover:border-emerald-500/50 hover:bg-slate-800 hover:text-white disabled:opacity-50"
              >
                {p.label}
              </button>
            ))}
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800/80 pb-2.5">
        <Segmented
          value={tab}
          onChange={switchTab}
          options={[
            { value: 'single', label: 'Single gametype' },
            { value: 'queue', label: tab === 'queue' ? `Custom playlist (${queueSteps.length})` : 'Custom playlist' },
            { value: 'playlist', label: 'Engine playlist' },
          ]}
        />
        {tab !== 'playlist' && (
          <Toggle
            checked={form.repeat_maps !== false}
            disabled={disabled}
            onChange={(v) => patch({ repeat_maps: v, repeat_modes: v })}
            label={tab === 'queue' ? 'Loop playlist' : 'Loop map rotation'}
          />
        )}
      </div>

      {tab === 'single' && (
        <div className="space-y-3">
          <div>
            <div className="mb-1.5 flex items-center justify-between text-xs">
              <span className="font-medium text-slate-300">1. Choose gametype</span>
              {currentModeMeta?.description && (
                <span className="text-slate-400">{currentModeMeta.description}</span>
              )}
            </div>
            <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-3 lg:grid-cols-4">
              {cat.modes.map((g) => {
                const active = g.value === activeSingleMode;
                const count = g.compatible_map_count ?? cat.maps.filter((m) => isMapCompatible(m, g.value)).length;
                return (
                  <button
                    key={g.value}
                    type="button"
                    disabled={disabled}
                    onClick={() => selectSingleMode(g.value)}
                    className={cx(
                      'flex flex-col items-start rounded-lg border px-2.5 py-2 text-left transition disabled:opacity-50',
                      active
                        ? 'border-emerald-500 bg-emerald-500/15 text-white shadow-sm'
                        : 'border-slate-800 bg-slate-900/70 text-slate-300 hover:border-slate-700 hover:bg-slate-800/80',
                    )}
                  >
                    <div className="flex w-full items-center justify-between gap-1">
                      <span className="truncate text-xs font-semibold">{g.label}</span>
                      <span className={cx('rounded px-1.5 py-0.5 text-[10px] font-mono', active ? 'bg-emerald-500/25 text-emerald-200' : 'bg-slate-800 text-slate-400')}>
                        {g.value}
                      </span>
                    </div>
                    <span className="mt-0.5 text-[11px] text-slate-400">
                      {count} compatible {count === 1 ? 'map' : 'maps'}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>

          <div>
            <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-xs">
              <span className="font-medium text-slate-300">
                2. Compatible maps for {currentModeMeta?.label || activeSingleMode} ({(form.maps || []).length} selected)
              </span>
              <div className="flex flex-wrap items-center gap-1.5">
                {compatibleMaps.some((m) => m.filtered) && compatibleMaps.some((m) => !m.filtered) && (
                  <button
                    type="button"
                    onClick={() => setShowVariants((v) => !v)}
                    className="rounded border border-slate-700 bg-slate-900 px-2 py-0.5 text-[11px] text-slate-300 hover:bg-slate-800"
                  >
                    {showVariants ? 'Hide 4v4 / variants' : 'Show 4v4 / variants'}
                  </button>
                )}
                <button
                  type="button"
                  disabled={disabled}
                  onClick={() => {
                    const core = compatibleMaps.filter((m) => !m.filtered && m.category !== 'custom').map((m) => m.package);
                    const next = core.length ? core : compatibleMaps.map((m) => m.package);
                    const pinned = next.includes(form.map) ? form.map : next[0];
                    patch({ maps: next, modes: [activeSingleMode], map: pinned, mode: activeSingleMode, map_index: Math.max(0, next.indexOf(pinned)), mode_index: 0 });
                  }}
                  className="rounded border border-slate-700 bg-slate-900 px-2 py-0.5 text-[11px] text-slate-300 hover:bg-slate-800 disabled:opacity-50"
                >
                  All standard
                </button>
                <button
                  type="button"
                  disabled={disabled}
                  onClick={() => {
                    const keep = (form.maps || []).includes(form.map) ? form.map : (visibleCompatibleMaps[0]?.package || 'HeloDeck');
                    patch({ maps: [keep], modes: [activeSingleMode], map: keep, mode: activeSingleMode, map_index: 0, mode_index: 0 });
                  }}
                  className="rounded border border-slate-700 bg-slate-900 px-2 py-0.5 text-[11px] text-slate-300 hover:bg-slate-800 disabled:opacity-50"
                >
                  Single map only
                </button>
              </div>
            </div>

            <div className="grid max-h-56 grid-cols-2 gap-1.5 overflow-y-auto pr-1 sm:grid-cols-3 xl:max-h-none">
              {visibleCompatibleMaps.filter((m) => m.category !== 'custom').map(mapTile)}
            </div>
            {visibleCompatibleMaps.some((m) => m.category === 'custom') && (
              <>
                <div className="mb-1.5 mt-3 text-xs font-medium text-slate-300">Custom maps found on this node</div>
                <div className="grid gap-1.5 sm:grid-cols-2">
                  {visibleCompatibleMaps.filter((m) => m.category === 'custom').map(mapTile)}
                </div>
              </>
            )}

            {incompatibleMaps.length > 0 && (
              <p className="mt-1.5 text-[11px] text-slate-500">
                Filtered out {incompatibleMaps.length} incompatible {incompatibleMaps.length === 1 ? 'map' : 'maps'} lacking {activeSingleMode} sublevels/objectives ({incompatibleMaps.slice(0, 5).map((m) => m.name).join(', ')}{incompatibleMaps.length > 5 ? '…' : ''}).
              </p>
            )}
          </div>
        </div>
      )}

      <CustomMapNotes maps={unapprovedMaps} problems={cat.problems} />

      {tab === 'queue' && (
        <div className="space-y-2">
          {perMatch && library}
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-400">
            {perMatch ? (
              <Segmented
                value={form.shuffle ? 'shuffle' : 'order'}
                onChange={(v) => !disabled && patch({ shuffle: v === 'shuffle' })}
                options={[{ value: 'order', label: 'In order' }, { value: 'shuffle', label: 'Shuffle' }]}
              />
            ) : <span>Shuffle and mutators per match need a newer blr-node.</span>}
            <Button size="sm" icon={Plus} disabled={disabled || queueSteps.length >= MAX_MATCHES} onClick={addQueueRow}>
              Add match
            </Button>
          </div>
          <p className="text-[11px] text-slate-500">
            {form.shuffle ? 'Every match plays once, then the list is shuffled again. ' : ''}
            Up to {MAX_MATCHES} matches. A changed list starts from the beginning after the current match.
          </p>
          <div className={cx('max-h-96 space-y-1.5 overflow-y-auto pr-1', !compact && 'xl:max-h-none')}>
            {queueSteps.map((step, idx) => {
              const rowCompatMaps = cat.maps.filter((m) => isMapCompatible(m, step.mode));
              return (
                <div key={idx} className="@container rounded-lg border border-slate-800 bg-slate-900/60 p-2 text-xs">
                <div className={cx('grid grid-cols-[auto_1fr_1fr_auto] items-center gap-2', perMatch && '@xl:grid-cols-[auto_1fr_1fr_10rem_auto]')}>
                  <span className="rounded bg-slate-800 px-2 py-1 font-mono text-[11px] font-semibold text-slate-400">#{idx + 1}</span>
                  <Select
                    aria-label={`Gametype of match ${idx + 1}`}
                    disabled={disabled}
                    value={step.mode}
                    onChange={(e) => updateQueueRow(idx, 'mode', e.target.value)}
                    className="py-1.5 text-xs"
                  >
                    {cat.modes.map((g) => (
                      <option key={g.value} value={g.value}>{g.label} ({g.value})</option>
                    ))}
                  </Select>
                  <Select
                    aria-label={`Map of match ${idx + 1}`}
                    disabled={disabled}
                    value={step.map}
                    onChange={(e) => updateQueueRow(idx, 'map', e.target.value)}
                    className="py-1.5 text-xs"
                  >
                    {rowCompatMaps.map((m) => (
                      <option key={m.package} value={m.package}>
                        {m.name}{m.filtered ? ' (Variant/4v4)' : ''}{m.approved === false ? ' (this PC only)' : ''}
                      </option>
                    ))}
                  </Select>
                  {perMatch && (
                    <Select
                      aria-label={`Mutators of match ${idx + 1}`}
                      disabled={disabled}
                      value={step.mutators ? 'own' : 'lobby'}
                      onChange={(e) => updateQueueRow(idx, 'mutators', e.target.value === 'own' ? {} : null)}
                      className="order-last col-span-full py-1.5 text-xs @xl:order-none @xl:col-span-1"
                    >
                      <option value="lobby">Lobby mutators</option>
                      <option value="own">Own mutators</option>
                    </Select>
                  )}
                  <div className="flex items-center gap-1">
                    <button
                      type="button"
                      disabled={disabled || idx === 0}
                      onClick={() => moveQueueRow(idx, -1)}
                      className="rounded p-1 text-slate-400 hover:bg-slate-800 hover:text-white disabled:opacity-30"
                      title="Move up"
                    >
                      <ArrowUp size={13} />
                    </button>
                    <button
                      type="button"
                      disabled={disabled || idx === queueSteps.length - 1}
                      onClick={() => moveQueueRow(idx, 1)}
                      className="rounded p-1 text-slate-400 hover:bg-slate-800 hover:text-white disabled:opacity-30"
                      title="Move down"
                    >
                      <ArrowDown size={13} />
                    </button>
                    <button
                      type="button"
                      disabled={disabled || queueSteps.length <= 2}
                      onClick={() => removeQueueRow(idx)}
                      className="rounded p-1 text-red-400 hover:bg-red-500/15 disabled:opacity-30"
                      title="Remove match"
                    >
                      <Trash2 size={13} />
                    </button>
                  </div>
                </div>
                {step.mutators && (
                  <div className="mt-2">
                    <MutatorSettings value={step.mutators} disabled={disabled} onChange={(v) => updateQueueRow(idx, 'mutators', v)} />
                  </div>
                )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {tab === 'playlist' && (
        <div className="grid gap-3 sm:grid-cols-2">
          <Field
            label="FoxPlaylists.ini section name"
            hint="BLR.exe drives map/mode cycling internally from cooked FoxPlaylists.ini (restarts slot on change)."
          >
            <Select
              disabled={disabled}
              value={cat.playlists.includes(form.playlist) ? form.playlist : '__custom'}
              onChange={(e) => {
                const v = e.target.value;
                if (v === '__custom') return;
                const hint = PLAYLIST_BOOT_HINTS[v] || { map: 'HeloDeck', mode: 'TDM' };
                patch({ playlist: v, map: hint.map, mode: hint.mode, maps: [hint.map], modes: [hint.mode], map_index: 0, mode_index: 0 });
              }}
            >
              {cat.playlists.map((p) => <option key={p} value={p}>{p}</option>)}
              {form.playlist && !cat.playlists.includes(form.playlist) && (
                <option value="__custom">Custom: {form.playlist}</option>
              )}
            </Select>
          </Field>
          <Field label="Custom playlist name (optional)" hint="Exact section prefix in FoxPlaylists.ini">
            <Input
              disabled={disabled}
              placeholder="e.g. TDM_GoalScore90"
              value={form.playlist || ''}
              onChange={(e) => patch({ playlist: e.target.value })}
            />
          </Field>
        </div>
      )}
    </div>
  );
}
