import { useEffect, useState } from 'react';
import { Banner, Button, Field, Input, Pill, Select, inputClass } from './ui';
import gearItems from './gearItems.json';

// key, label, state on a normal server
const RULES = [
  ['headshots_only', 'Headshots only', false],
  ['infinite_sprint', 'Infinite sprint', false],
  ['cosmetic_armor', 'Cosmetic armor (looks only, no stats)', false],
  ['cosmetic_weapons', 'Cosmetic weapons (looks only, no stats)', false],
  ['default_loadout', 'Default loadout for everyone', false],
  ['freeze_at_start', 'Freeze players at match start', false],
  ['force_cp_reset', 'Reset CP on death or round', false],
  ['disable_change_teams', 'Block team changes', false],
  ['disable_join_in_progress', 'Block joining a running match', false],
  ['sort_parties', 'Keep parties together', false],
  ['sort_clans', 'Keep clans together', false],
];
const ALLOWED = [
  ['allow_headshots', 'Headshots'], ['allow_primaries', 'Primary weapons'], ['allow_secondaries', 'Secondary weapons'],
  ['allow_gear', 'Gear'], ['allow_tactical_gear', 'Tactical gear'], ['allow_depots', 'Depots'], ['allow_hrv', 'HRV'],
  ['allow_datanodes', 'Datanodes'], ['allow_elemental_ammo', 'Elemental ammo'], ['health_regen', 'Health regeneration'],
  ['team_rebalance', 'Team rebalance'],
];
// key, label, placeholder of a normal server, min, max, step, hint
const NUMBERS = [
  ['health_multiplier', 'Health ×', '1', 0.1, 10, 0.1],
  ['stamina_multiplier', 'Stamina ×', '1', 0.1, 10, 0.1, 'Size and regeneration together'],
  ['gravity', 'Gravity ×', '1', 0.1, 3, 0.1, 'Below 1 is low gravity'],
  ['jump_height', 'Jump height ×', '1', 0.25, 10, 0.25, '3 is a super jump'],
  ['cp_multiplier', 'CP ×', '1', 0, 10, 0.1],
  ['starting_cp', 'Starting CP', 'default', 0, 10000, 1],
  ['cp_cap', 'CP cap', 'default', 0, 100000, 1],
  ['ping_limit', 'Ping limit', 'default', 0, 999, 1],
  ['rounds', 'Rounds', 'default', 1, 20, 1],
  ['team_spawn_tickets', 'Team tickets', 'off', 0, 1000, 1, 'Team or personal, not both'],
  ['personal_spawn_tickets', 'Personal tickets', 'off', 0, 100, 1],
];
const ARMOR = [['helmet', 'Helmet'], ['upper_body', 'Upper armor'], ['lower_body', 'Lower armor']];
// key, label, the "allowed" rule that takes the weapon away
const WEAPONS = [['primary', 'Primary', 'allow_primaries'], ['secondary', 'Secondary', 'allow_secondaries']];
// Depot weapons go in the secondary slot. The rest of the depot list is supplies.
const SUPPLIES = [20000, 20001, 20010];
const DEPOT_WEAPONS = gearItems.depot.filter(([id]) => !SUPPLIES.includes(id));
const ATTACHMENTS = 4;
const DEPOTS = 5;
// Values of a slot, next to item ids. The node uses the same two in its lists.
const OWN = 0;
const DISABLED = -1;
const LABELS = Object.fromEntries([...RULES, ...NUMBERS, ...ALLOWED.map(([k, l]) => [k, `No ${l.toLowerCase()}`]),
  ['loadout', 'Forced loadout'], ['gear', 'Forced gear'], ['primary', 'Forced primary'],
  ['secondary', 'Forced secondary'], ['depots', 'Forced depots']]);

export function MutatorBadges({ active }) {
  if (!active?.length) return null;
  return (
    <div className="mt-1 flex flex-wrap gap-1">
      {active.map((k) => <Pill key={k} color="purple">{LABELS[k] || k}</Pill>)}
    </div>
  );
}

function Check({ checked, onChange, label, disabled }) {
  return (
    <label className="flex items-center gap-2 text-sm text-slate-300">
      <input type="checkbox" className="accent-emerald-600" checked={checked} disabled={disabled}
        onChange={(e) => onChange(e.target.checked)} />
      {label}
    </label>
  );
}

function ItemSelect({ items, label, value = OWN, onChange, disabled, canDisable }) {
  const options = gearItems[items];
  const depotWeapons = items === 'secondary' ? DEPOT_WEAPONS : [];
  return (
    <Field label={label}>
      <Select value={value} disabled={disabled} onChange={(e) => onChange(Number(e.target.value))}>
        <option value={OWN}>Player&apos;s own</option>
        {canDisable && <option value={DISABLED}>{label} [DISABLED]</option>}
        {value > 0 && ![...options, ...depotWeapons].some(([id]) => id === value) && <option value={value}>Item {value}</option>}
        {options.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
        {depotWeapons.length > 0 && (
          <optgroup label="Depot weapons">
            {depotWeapons.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
          </optgroup>
        )}
      </Select>
    </Field>
  );
}

/** `list` with slot `i` set, without the untouched slots at the end. Undefined when no slot is set. */
function withSlot(list, i, v, size) {
  const next = Array.from({ length: size }, (_, j) => (j === i ? v : list[j] || OWN));
  while (next.length && next[next.length - 1] === OWN) next.pop();
  return next.length ? next : undefined;
}

/** Collapsible, or always open as a `panel`. The grids follow the width of the box, not of the window. */
export default function MutatorSettings({ value, onChange, disabled, panel }) {
  const mutators = value || {};
  const set = (key, v) => {
    const { [key]: _old, ...rest } = mutators;
    onChange(v === undefined ? rest : { ...rest, [key]: v });
  };
  const gear = mutators.gear || {};
  const setGear = (key, v) => {
    const { [key]: _old, ...rest } = gear;
    const next = v === undefined ? rest : { ...rest, [key]: v };
    set('gear', Object.keys(next).length ? next : undefined);
  };
  const attachments = gear.attachments || [];
  const depots = mutators.depots || [];
  // "Disabled" is the same rule as the checkbox above, so the two always agree.
  const setWithRule = (key, rule, v) => {
    const { [key]: _item, [rule]: _rule, ...rest } = mutators;
    if (v === DISABLED) onChange({ ...rest, [rule]: false });
    else onChange(v === OWN ? rest : { ...rest, [key]: v });
  };
  const setTactical = (v) => {
    const { tactical: _item, ...worn } = gear;
    const { gear: _gear, allow_tactical_gear: _rule, ...rest } = mutators;
    const next = v > 0 ? { ...worn, tactical: v } : worn;
    onChange({ ...rest, ...(v === DISABLED && { allow_tactical_gear: false }),
      ...(Object.keys(next).length > 0 && { gear: next }) });
  };
  const count = Object.keys(mutators).length;
  const Box = panel ? 'section' : 'details';
  const Title = panel ? 'h3' : 'summary';
  return (
    <Box className="@container rounded-lg border border-slate-800 bg-slate-950/40 p-3">
      <Title className={`text-sm font-medium text-slate-200 ${panel ? '' : 'cursor-pointer'}`}>
        Mutators {count ? <Pill color="purple" className="ml-1">{count} changed</Pill> : <span className="text-xs text-slate-500">normal server</span>}
      </Title>
      <div className="mt-3 space-y-4">
        <div className="flex items-start justify-between gap-3">
          <p className="text-xs text-slate-400">
            Applied live without a restart. Health, stamina, jump, weapons and gear start at a player&apos;s next spawn.
          </p>
          {count > 0 && <Button size="sm" className="shrink-0 whitespace-nowrap" disabled={disabled} onClick={() => onChange({})}>Clear all</Button>}
        </div>
        <div className="grid gap-2 @md:grid-cols-2">
          {RULES.map(([k, label, normal]) => (
            <Check key={k} label={label} disabled={disabled} checked={mutators[k] ?? normal}
              onChange={(v) => set(k, v === normal ? undefined : v)} />
          ))}
        </div>
        <div>
          <div className="mb-1 text-xs font-medium text-slate-400">Allowed in this lobby</div>
          <div className="grid grid-cols-2 gap-2 @lg:grid-cols-3">
            {ALLOWED.map(([k, label]) => (
              <Check key={k} label={label} disabled={disabled} checked={mutators[k] ?? true}
                onChange={(v) => set(k, v ? undefined : false)} />
            ))}
          </div>
        </div>
        <div className="grid grid-cols-2 gap-3 @md:grid-cols-3 @xl:grid-cols-4">
          {NUMBERS.map(([k, label, normal, min, max, step, hint]) => (
            <Field key={k} label={label} hint={hint}>
              <Input type="number" min={min} max={max} step={step} placeholder={normal} disabled={disabled}
                value={mutators[k] ?? ''}
                onChange={(e) => set(k, e.target.value === '' ? undefined : e.target.valueAsNumber)} />
            </Field>
          ))}
        </div>
        <Field label="Forced loadout code" hint="Weapons only, from the in-game share button. Empty: players use their own.">
          <Input value={mutators.loadout || ''} disabled={disabled} placeholder="BLR1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX"
            onChange={(e) => set('loadout', e.target.value || undefined)} />
        </Field>
        <div>
          <div className="mb-1 text-xs font-medium text-slate-400">Forced weapons (default parts, replaces that weapon of a loadout code)</div>
          <div className="grid grid-cols-2 gap-3">
            {WEAPONS.map(([key, label, rule]) => (
              <ItemSelect key={key} items={key} label={label} canDisable disabled={disabled}
                value={mutators[rule] === false ? DISABLED : mutators[key]} onChange={(v) => setWithRule(key, rule, v)} />
            ))}
          </div>
        </div>
        <div>
          <div className="mb-1 text-xs font-medium text-slate-400">Forced gear and armor</div>
          <div className="grid grid-cols-2 gap-3 @xl:grid-cols-4">
            {ARMOR.map(([slot, label]) => (
              <ItemSelect key={slot} items={slot} label={label} value={gear[slot]} disabled={disabled}
                onChange={(v) => setGear(slot, v || undefined)} />
            ))}
            <ItemSelect items="tactical" label="Tactical item" canDisable disabled={disabled}
              value={mutators.allow_tactical_gear === false ? DISABLED : gear.tactical} onChange={setTactical} />
            {Array.from({ length: ATTACHMENTS }, (_, i) => (
              <ItemSelect key={i} items="attachment" label={`Gear ${i + 1}`} canDisable disabled={disabled}
                value={attachments[i]} onChange={(v) => setGear('attachments', withSlot(attachments, i, v, ATTACHMENTS))} />
            ))}
          </div>
        </div>
        <div>
          <div className="mb-1 text-xs font-medium text-slate-400">Forced depot items (a disabled slot cannot be bought)</div>
          <div className="grid grid-cols-2 gap-3 @lg:grid-cols-3">
            {Array.from({ length: DEPOTS }, (_, i) => (
              <ItemSelect key={i} items="depot" label={`Depot ${i + 1}`} canDisable disabled={disabled}
                value={depots[i]} onChange={(v) => set('depots', withSlot(depots, i, v, DEPOTS))} />
            ))}
          </div>
        </div>
      </div>
    </Box>
  );
}

/** The lobby editor: raw JSON left, match settings in the middle, mutators right. Each column scrolls on its own on a
 *  wide screen; a narrow one stacks them with the match settings first. */
export function LobbyColumns({ json, children, mutators }) {
  return (
    <div className="grid gap-4 xl:min-h-0 xl:flex-1 xl:grid-cols-[minmax(16rem,1fr)_minmax(0,2fr)_minmax(22rem,1.5fr)] xl:grid-rows-[minmax(0,1fr)]">
      <div className="order-3 min-w-0 xl:order-1 xl:min-h-0">{json}</div>
      <div className="order-1 min-w-0 space-y-3.5 xl:order-2 xl:min-h-0 xl:overflow-y-auto xl:pr-1">{children}</div>
      <div className="order-2 min-w-0 xl:order-3 xl:min-h-0 xl:overflow-y-auto xl:pr-1">{mutators}</div>
    </div>
  );
}

const kind = (v) => (Array.isArray(v) ? 'list' : v === null ? 'null' : typeof v);

/** Edits every setting of the lobby as JSON. Nothing is saved until the form itself is applied. `onDraft` hears whether
 *  there are edits that are not in the form yet, so the page does not save without them. */
export function RawLobbyJson({ form, onChange, onDraft, hidden = [], disabled }) {
  const [text, setText] = useState(null);
  const [error, setError] = useState('');
  const draft = text !== null;
  useEffect(() => { onDraft?.(draft); }, [draft, onDraft]);
  const visible = Object.fromEntries(Object.entries(form).filter(([k, v]) => v !== undefined && !hidden.includes(k)));
  const use = () => {
    let next;
    try { next = JSON.parse(text); } catch (e) { setError(`Not valid JSON: ${e.message}`); return; }
    if (kind(next) !== 'object') { setError('The lobby must be a JSON object.'); return; }
    for (const [k, v] of Object.entries(next)) {
      if (!(k in visible)) { setError(`Unknown setting: ${k}`); return; }
      if (visible[k] !== '' && kind(v) !== kind(visible[k])) { setError(`${k} must be a ${kind(visible[k])}.`); return; }
    }
    const missing = Object.keys(visible).filter((k) => !(k in next));
    if (missing.length) { setError(`Missing: ${missing.join(', ')}`); return; }
    setError('');
    setText(null);
    onChange({ ...form, ...next });
  };
  return (
    <section className="flex h-full flex-col gap-2 rounded-lg border border-slate-800 bg-slate-950/40 p-3">
      <h3 className="text-sm font-medium text-slate-200">Raw JSON</h3>
      {error && <Banner tone="red">{error}</Banner>}
      <textarea spellCheck={false} rows={18} disabled={disabled} aria-label="Raw JSON"
        className={`${inputClass} mono min-h-0 flex-1 resize-none text-xs`}
        value={text ?? JSON.stringify(visible, null, 2)} onChange={(e) => setText(e.target.value)} />
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="primary" disabled={disabled || !draft} onClick={use}>Use this JSON</Button>
        <Button size="sm" disabled={!draft} onClick={() => { setText(null); setError(''); }}>Undo</Button>
        <span className="text-xs text-slate-500">
          {draft ? 'Use or undo these edits before you apply.' : 'Fills the form. The lobby changes when you apply it.'}
        </span>
      </div>
    </section>
  );
}
