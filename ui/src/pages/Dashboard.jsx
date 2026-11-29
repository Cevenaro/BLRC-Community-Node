import { LayoutDashboard, ShieldCheck, Users } from 'lucide-react';
import { useApi } from '../hooks';
import { Banner, PageHeader, Pill, Spinner, Stat, fmtBytes, fmtDuration } from '../components/ui';

export default function Dashboard() {
  const { data, error, loading } = useApi('/status', { interval: 3000 });
  if (loading && !data) return <Spinner />;
  if (!data) return <Banner tone="red">{error || 'Could not load the node'}</Banner>;

  const official = data.tier === 'official';
  const ports = Array.isArray(data.port_range) && data.port_range.length === 2
    ? `UDP ${data.port_range[0]}–${data.port_range[1]}`
    : '-';

  return (
    <>
      <PageHeader
        icon={LayoutDashboard}
        title={data.name || 'Node'}
        subtitle="Local node panel. Instance slots, capacity, and FoxEntry rotation are managed here; Main Server applies the authoritative browser tag."
        actions={(
          <div className="flex flex-wrap items-center gap-2">
            <Pill color={official ? 'green' : 'sky'}>
              <ShieldCheck size={13} />
              {official ? '[OFFICIAL] Trophy' : '[COMMUNITY] Star'}
            </Pill>
            <Pill color={data.main_server ? 'green' : 'red'}>
              {data.main_server ? 'Main Server link up' : 'Main Server link down'}
            </Pill>
            <Pill color={data.remote_control ? 'sky' : 'gray'}>
              {data.remote_control ? 'Remote control opt-in: ON' : 'Remote control opt-in: OFF'}
            </Pill>
          </div>
        )}
      />
      {error && <Banner tone="amber">{error}</Banner>}
      <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
        <Stat
          label="Public host"
          value={data.public_host || '-'}
          hint={data.region ? `Region ${data.region} · ${ports}` : ports}
        />
        <Stat
          label="Release"
          value={data.release || '-'}
          hint={`Server tag ${data.tag || (official ? '[OFFICIAL]' : '[COMMUNITY]')}`}
        />
        <Stat
          label="Main Server"
          value={data.main_server ? 'Connected' : 'Disconnected'}
          tone={data.main_server ? 'good' : 'bad'}
          hint={`Player data via ${data.data_source || 'shim'}`}
        />
        <Stat
          label="Game server slots"
          value={`${data.servers_running ?? 0} / ${data.servers_total ?? 0}`}
          hint={`Max capacity ${data.max_servers ?? '-'} (${data.boot_concurrency ? `${data.boot_concurrency} boot concurrency` : 'unlimited boot'})`}
        />
        <Stat
          label="Players online"
          value={data.players_online ?? 0}
          hint="Connected human agents across running slots"
        />
        <Stat
          label="Server memory"
          value={data.rss ? fmtBytes(data.rss) : '0 B'}
          hint={data.cpu_seconds ? `${data.cpu_seconds}s CPU time` : 'Working set across BLR.exe instances'}
        />
        <Stat
          label="Node uptime"
          value={fmtDuration(data.uptime || 0)}
          hint="Supervisor runtime since node start"
        />
        <Stat
          label="Process crashes"
          value={data.crashes ?? 0}
          tone={data.crashes ? 'warn' : undefined}
          hint={data.crashes ? 'Watchdog / exit restarts recorded' : 'Zero crashes across active slots'}
        />
      </div>
      <div className="flex flex-wrap items-center gap-2 text-xs text-slate-400">
        <Users size={14} className="text-slate-500" />
        <span>
          Open <b>Game servers</b> to add or remove persistent instances, steer FoxEntry map/gametype rotation live, kick players, or reset matches to intermission.
        </span>
      </div>
    </>
  );
}
