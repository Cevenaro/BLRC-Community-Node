import { NavLink, Outlet, useNavigate } from 'react-router-dom';
import { Cog, Crosshair, Gamepad2, LayoutDashboard, Link2, LogOut, Package } from 'lucide-react';
import { api } from '../api';
import { useSession } from '../App';
import { cx } from './ui';

const NAV = [
  { group: 'This node', items: [
    { to: '/', label: 'Dashboard', icon: LayoutDashboard, end: true },
    { to: '/servers', label: 'Game servers', icon: Gamepad2 },
    { to: '/dlc', label: 'DLC', icon: Package },
    { to: '/onboarding', label: 'Onboarding', icon: Link2 },
    { to: '/settings', label: 'Settings', icon: Cog },
  ] },
];

export default function Layout() {
  const { user, version, refresh } = useSession();
  const navigate = useNavigate();

  const logout = async () => {
    await api.post('/auth/logout').catch(() => {});
    await refresh();
    navigate('/login');
  };

  return (
    <div className="flex h-full">
      <aside className="flex w-56 shrink-0 flex-col border-r border-slate-800 bg-slate-950">
        <div className="flex items-center gap-2 px-4 py-4">
          <Crosshair className="text-emerald-400" size={20} />
          <div>
            <div className="text-sm font-bold tracking-wide text-emerald-400">BLRC NODE</div>
            <div className="text-[11px] text-slate-500">{version}</div>
          </div>
        </div>
        <nav className="flex-1 overflow-y-auto px-2 pb-4">
          {NAV.map((g) => (
            <div key={g.group} className="mt-3">
              <div className="px-2 pb-1 text-[11px] font-semibold uppercase tracking-wider text-slate-500">{g.group}</div>
              {g.items.map((i) => (
                <NavLink
                  key={i.to}
                  to={i.to}
                  end={i.end}
                  className={({ isActive }) => cx(
                    'flex items-center gap-2 rounded-lg px-2 py-1.5 text-sm',
                    isActive ? 'bg-emerald-500/10 text-emerald-300' : 'text-slate-400 hover:bg-slate-900 hover:text-slate-200',
                  )}
                >
                  <i.icon size={16} /> {i.label}
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
        <div className="border-t border-slate-800 px-3 py-3 text-xs">
          <div className="flex items-center justify-between">
            <div>
              <div className="font-medium text-slate-300">{user?.username}</div>
              <div className="text-slate-500">owner</div>
            </div>
            <button type="button" onClick={logout} className="rounded-md p-1.5 text-slate-400 hover:bg-slate-800 hover:text-slate-200" title="Sign out">
              <LogOut size={16} />
            </button>
          </div>
        </div>
      </aside>
      <main className="min-w-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-[1500px] space-y-5 p-6">
          <Outlet />
        </div>
      </main>
    </div>
  );
}
