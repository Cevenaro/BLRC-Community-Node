import { Field, Input, Select } from './ui';

const difficulties = new Map([
  ['stock', 'Stock (off)'],
  ['easy', 'Easy'],
  ['normal', 'Normal'],
  ['hard', 'Hard'],
  ['veteran', 'Veteran'],
]);

// Form updates are immutable, including RotationBuilder's map and mode arrays.
export function difficultyOnly(form, initial) {
  return initial && form.bot_difficulty !== initial.bot_difficulty
    && Object.keys(form).every((k) => k === 'bot_difficulty' || form[k] === initial[k]);
}

export function validBotSettings({ bots, bot_difficulty }) {
  return Number.isInteger(bots) && bots >= 0 && bots <= 31
    && (bot_difficulty === undefined || difficulties.has(bot_difficulty));
}

export function BotFields({ form, set, disabled }) {
  const difficulty = form.bot_difficulty;
  const supported = difficulty !== undefined;
  const invalid = supported && !difficulties.has(difficulty);
  return (
    <>
      <Field label="Bots" hint={form.bots === '' ? 'Enter the configured count' : null}>
        <Input type="number" min={0} max={31} disabled={disabled} value={form.bots}
          onChange={(e) => set('bots', e.target.value === '' ? '' : e.target.valueAsNumber)} />
      </Field>
      <Field label="Bot difficulty" hint={invalid ? 'Choose a valid difficulty' : null}>
        <Select disabled={disabled || !supported} value={difficulties.has(difficulty) ? difficulty : ''}
          onChange={(e) => set('bot_difficulty', e.target.value)}>
          {!supported && <option value="">Unsupported</option>}
          {invalid && <option value="" disabled>Invalid</option>}
          {supported && Array.from(difficulties, ([value, label]) => <option key={value} value={value}>{label}</option>)}
        </Select>
      </Field>
    </>
  );
}

// A mismatch can also be a runtime fallback to Stock, not just a queued change.
export function BotStatus({ saved, active }) {
  const label = difficulties.get(saved);
  if (!label) return <div className="text-xs text-slate-500">Bot difficulty: {saved == null ? 'unsupported' : 'unknown'}</div>;
  const different = difficulties.has(active) && active !== saved;
  return (
    <div className={different ? 'text-xs text-amber-300' : 'text-xs text-slate-400'}>
      {different ? `Bots · Saved: ${label} · Active: ${difficulties.get(active)}`
        : `${active === saved ? 'Bot difficulty' : 'Saved difficulty'}: ${label}`}
    </div>
  );
}

export function BotHint() {
  return <p className="text-xs text-slate-400">Changing only bot difficulty takes effect next match without a restart. Stock turns off Better Bots, not the bots themselves.</p>;
}
