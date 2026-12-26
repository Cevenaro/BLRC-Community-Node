import { Loader2 } from 'lucide-react';

export const cx = (...c) => c.filter(Boolean).join(' ');

export function PageHeader({ icon: Icon, title, subtitle, actions }) {
  return (
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h1 className="flex items-center gap-2 text-xl font-semibold text-slate-100">
          {Icon && <Icon size={22} className="text-emerald-400" />} {title}
        </h1>
        {subtitle && <p className="mt-1 text-sm text-slate-400">{subtitle}</p>}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  );
}

export function Card({ title, actions, children, className, bodyClass }) {
  return (
    <section className={cx('rounded-xl border border-slate-800 bg-slate-900/60', className)}>
      {(title || actions) && (
        <header className="flex items-center justify-between gap-2 border-b border-slate-800 px-4 py-2.5">
          <h2 className="text-sm font-semibold text-slate-200">{title}</h2>
          {actions && <div className="flex items-center gap-2">{actions}</div>}
        </header>
      )}
      <div className={cx('p-4', bodyClass)}>{children}</div>
    </section>
  );
}

const BTN = {
  primary: 'bg-emerald-600 hover:bg-emerald-500 text-white border-emerald-500',
  sky: 'bg-sky-600 hover:bg-sky-500 text-white border-sky-500',
  danger: 'bg-red-600 hover:bg-red-500 text-white border-red-500',
  warn: 'bg-amber-600 hover:bg-amber-500 text-white border-amber-500',
  outline: 'bg-slate-900 hover:bg-slate-800 text-slate-200 border-slate-700',
  ghost: 'bg-transparent hover:bg-slate-800 text-slate-300 border-transparent',
};

export function Button({ variant = 'outline', size = 'md', busy, icon: Icon, children, className, ...props }) {
  return (
    <button
      type="button"
      {...props}
      disabled={busy || props.disabled}
      className={cx(
        'inline-flex items-center justify-center gap-1.5 rounded-lg border font-medium transition disabled:cursor-not-allowed disabled:opacity-50',
        size === 'sm' ? 'px-2.5 py-1 text-xs' : 'px-3 py-1.5 text-sm',
        BTN[variant],
        className,
      )}
    >
      {busy ? <Loader2 size={size === 'sm' ? 13 : 15} className="animate-spin" /> : Icon && <Icon size={size === 'sm' ? 13 : 15} />}
      {children}
    </button>
  );
}

const PILL = {
  green: 'bg-emerald-500/15 text-emerald-300 ring-emerald-500/30',
  sky: 'bg-sky-500/15 text-sky-300 ring-sky-500/30',
  amber: 'bg-amber-500/15 text-amber-300 ring-amber-500/30',
  red: 'bg-red-500/15 text-red-300 ring-red-500/30',
  gray: 'bg-slate-500/15 text-slate-300 ring-slate-500/30',
  purple: 'bg-purple-500/15 text-purple-300 ring-purple-500/30',
};

export function Pill({ color = 'gray', children, className }) {
  return (
    <span className={cx('inline-flex items-center gap-1 whitespace-nowrap rounded-full px-2 py-0.5 text-xs font-medium ring-1 ring-inset', PILL[color], className)}>
      {children}
    </span>
  );
}

export const STATE_COLOR = {
  running: 'green', starting: 'sky', building: 'purple', stopping: 'amber', stopped: 'gray', failed: 'red',
};

export function StatePill({ state }) {
  return (
    <Pill color={STATE_COLOR[state] || 'gray'}>
      <span className={cx('h-1.5 w-1.5 rounded-full', state === 'running' ? 'bg-emerald-400' : state === 'failed' ? 'bg-red-400' : 'bg-current')} />
      {state}
    </Pill>
  );
}

export function Stat({ label, value, hint, tone }) {
  const toneClass = { good: 'text-emerald-300', warn: 'text-amber-300', bad: 'text-red-300' }[tone] || 'text-slate-100';
  return (
    <div className="rounded-xl border border-slate-800 bg-slate-900/60 px-4 py-3">
      <div className="text-xs font-medium text-slate-400">{label}</div>
      <div className={cx('mt-0.5 text-xl font-semibold tabular-nums', toneClass)}>{value}</div>
      {hint && <div className="mt-0.5 truncate text-xs text-slate-500" title={typeof hint === 'string' ? hint : undefined}>{hint}</div>}
    </div>
  );
}

export function Banner({ tone = 'amber', children, className }) {
  const t = {
    amber: 'border-amber-500/40 bg-amber-500/10 text-amber-200',
    red: 'border-red-500/40 bg-red-500/10 text-red-200',
    sky: 'border-sky-500/40 bg-sky-500/10 text-sky-200',
    green: 'border-emerald-500/40 bg-emerald-500/10 text-emerald-200',
  }[tone];
  return <div className={cx('rounded-lg border px-4 py-2.5 text-sm', t, className)}>{children}</div>;
}

export function Field({ label, hint, children, className }) {
  return (
    <label className={cx('block', className)}>
      <span className="mb-1 block text-xs font-medium text-slate-400">{label}</span>
      {children}
      {hint && <span className="mt-1 block text-xs text-slate-500">{hint}</span>}
    </label>
  );
}

export const inputClass =
  'w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100 placeholder-slate-600 focus:border-emerald-500 focus:outline-none focus:ring-2 focus:ring-emerald-500/30 disabled:opacity-60';

export function Input(props) {
  return <input {...props} className={cx(inputClass, props.className)} />;
}

export function Select({ children, ...props }) {
  return <select {...props} className={cx(inputClass, props.className)}>{children}</select>;
}

export function Toggle({ checked, onChange, disabled, label }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className="inline-flex items-center gap-2 disabled:opacity-50"
    >
      <span className={cx('relative inline-flex h-5 w-9 items-center rounded-full transition', checked ? 'bg-emerald-600' : 'bg-slate-700')}>
        <span className={cx('inline-block h-4 w-4 rounded-full bg-white transition', checked ? 'translate-x-4' : 'translate-x-0.5')} />
      </span>
      {label && <span className="text-sm text-slate-300">{label}</span>}
    </button>
  );
}

export function Segmented({ value, onChange, options }) {
  return (
    <div className="inline-flex rounded-lg border border-slate-700 bg-slate-950 p-0.5">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          onClick={() => onChange(o.value)}
          className={cx('rounded-md px-3 py-1 text-xs font-medium', value === o.value ? 'bg-slate-700 text-white shadow-sm' : 'text-slate-400 hover:text-slate-200')}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

export function Tabs({ tabs, value, onChange }) {
  return (
    <div className="flex flex-wrap gap-1 border-b border-slate-800">
      {tabs.map((t) => (
        <button
          key={t.value}
          type="button"
          onClick={() => onChange(t.value)}
          className={cx(
            '-mb-px border-b-2 px-3 py-2 text-sm font-medium',
            value === t.value ? 'border-emerald-500 text-emerald-300' : 'border-transparent text-slate-400 hover:text-slate-200',
          )}
        >
          {t.label}
        </button>
      ))}
    </div>
  );
}

export function Table({ columns, rows, empty = 'Nothing here yet', rowKey = (r, i) => i, maxHeight }) {
  return (
    <div className={cx('overflow-auto rounded-xl border border-slate-800', maxHeight)}>
      <table className="w-full text-left text-sm">
        <thead className="sticky top-0 bg-slate-900">
          <tr>
            {columns.map((c) => (
              <th key={c.key || c.label} className={cx('px-4 py-2 text-xs font-semibold uppercase tracking-wide text-slate-400', c.className)}>
                {c.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-800">
          {rows.length === 0 && (
            <tr><td colSpan={columns.length} className="px-4 py-6 text-center text-slate-500">{empty}</td></tr>
          )}
          {rows.map((r, i) => (
            <tr key={rowKey(r, i)} className="hover:bg-slate-800/40">
              {columns.map((c) => (
                <td key={c.key || c.label} className={cx('px-4 py-2.5 align-top', c.className)}>{c.render ? c.render(r) : r[c.key]}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function Spinner({ label = 'Loading...' }) {
  return (
    <div className="flex items-center gap-2 py-8 text-sm text-slate-400">
      <Loader2 size={16} className="animate-spin" /> {label}
    </div>
  );
}

/** `full` uses the whole window: title and footer stay put, and on a wide screen the content scrolls itself. */
export function Modal({ open, title, children, footer, onClose, wide, full }) {
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/70 p-4" onMouseDown={(e) => e.target === e.currentTarget && onClose?.()}>
      <div className={cx('w-full rounded-xl border border-slate-700 bg-slate-900 shadow-2xl',
        full ? 'flex h-full flex-col overflow-hidden' : cx('max-h-[90vh] overflow-auto', wide ? 'max-w-3xl' : 'max-w-md'))}>
        <div className="border-b border-slate-800 px-5 py-3 text-base font-semibold text-slate-100">{title}</div>
        <div className={cx('px-5 py-4', full && 'flex min-h-0 flex-1 flex-col overflow-y-auto xl:overflow-hidden')}>{children}</div>
        {footer && <div className="flex justify-end gap-2 border-t border-slate-800 px-5 py-3">{footer}</div>}
      </div>
    </div>
  );
}

// --- formatting ----------------------------------------------------------------

export function fmtBytes(n) {
  if (n == null) return '-';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(v >= 10 || i === 0 ? 0 : 1)} ${u[i]}`;
}

export function fmtDuration(sec) {
  if (sec == null) return '-';
  sec = Math.floor(sec);
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${sec % 60}s`;
  return `${sec}s`;
}

export function fmtTime(ts) {
  if (!ts) return '-';
  const d = typeof ts === 'number' ? new Date(ts * 1000) : new Date(ts);
  return d.toLocaleString('en-AU', { dateStyle: 'medium', timeStyle: 'short' });
}

export function fmtAgo(ts) {
  if (!ts) return 'never';
  const s = Date.now() / 1000 - (typeof ts === 'number' ? ts : new Date(ts).getTime() / 1000);
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}

export function Ago({ ts }) {
  return <span title={fmtTime(ts)}>{fmtAgo(ts)}</span>;
}
