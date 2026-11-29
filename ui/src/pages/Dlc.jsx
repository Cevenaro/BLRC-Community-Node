import { useState } from 'react';
import { AlertTriangle, CheckCircle2, FolderOpen, Package, RefreshCw, RotateCcw } from 'lucide-react';
import { api, errMsg } from '../api';
import { useCan } from '../App';
import { useApi } from '../hooks';
import { Banner, Button, Card, PageHeader, Pill, Spinner, Stat, Table, fmtBytes, fmtTime } from '../components/ui';

export default function Dlc() {
  const can = useCan();
  const owner = can('owner');
  const { data, error, loading, reload } = useApi('/dlc', { interval: 6000 });
  const [busy, setBusy] = useState('');
  const [msg, setMsg] = useState(null);

  const act = async (key, fn, okText) => {
    setBusy(key);
    setMsg(null);
    try {
      const res = await fn();
      if (okText) {
        setMsg({ tone: 'green', text: typeof okText === 'function' ? okText(res) : okText });
      }
      await reload();
    } catch (e) {
      setMsg({ tone: 'red', text: errMsg(e) });
    } finally {
      setBusy('');
    }
  };

  if (loading && !data) return <Spinner />;
  if (!data) return <Banner tone="red">{error || 'Could not load DLC status'}</Banner>;

  const bundleEntries = Object.entries(data.bundles || {});
  const totalUpks = bundleEntries.reduce(
    (sum, [, b]) => sum + Object.keys(b?.packages || {}).length,
    0,
  );
  const servers = data.servers || [];
  const runningServers = servers.filter((s) => s.state === 'running');
  const mountedServers = runningServers.filter((s) => s.mounted);
  const unmountedCount = runningServers.length - mountedServers.length;

  return (
    <>
      <PageHeader
        icon={Package}
        title="DLC"
        subtitle="Custom v1.40 DLC bundles staged under FoxGame/DLC/PCConsole on this node, their package GUIDs, SHA-256 digests, and live game-server mount status."
        actions={(
          <div className="flex flex-wrap gap-2">
            <Button
              icon={RefreshCw}
              busy={busy === 'rescan'}
              disabled={!owner}
              onClick={() => act('rescan', () => api.post('/dlc/rescan'), 'Rescanned FoxGame/DLC/PCConsole and reported status to Main Server.')}
            >
              Rescan disk
            </Button>
            {runningServers.length > 0 && (
              <Button
                icon={RotateCcw}
                variant={unmountedCount > 0 ? 'primary' : 'default'}
                busy={busy === 'reload-empty'}
                disabled={!owner}
                onClick={() => act(
                  'reload-empty',
                  () => api.post('/dlc/reload', { mode: 'when_empty' }),
                  (r) => `Reloaded ${(r.restarted || []).length} empty server(s); busy servers will reload as soon as they empty.`,
                )}
              >
                Reload empty servers
              </Button>
            )}
          </div>
        )}
      />

      {msg && <Banner tone={msg.tone}>{msg.text}</Banner>}
      {error && <Banner tone="amber">Connection interrupted: {error}</Banner>}
      {!data.configured && (
        <Banner tone="amber">
          Game executable (`blr_exe`) is not configured yet in Settings, so `Live/FoxGame/DLC/PCConsole` cannot be located.
        </Banner>
      )}
      {data.configured && !data.remote_control && (
        <Banner tone="sky">
          Remote server management is disabled on this node. Local DLC bundles under FoxGame/DLC/PCConsole are still scanned and mounted automatically.
        </Banner>
      )}
      {unmountedCount > 0 && bundleEntries.length > 0 && (
        <Banner tone="amber">
          {unmountedCount} running game server(s) are missing current DLC in live NetDriver MasterMap (stale boot and/or package not registered). Restart them so clients can replicate custom weapons.
        </Banner>
      )}

      <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
        <Stat
          label="Custom DLC Bundles"
          value={bundleEntries.length}
          hint={data.exists ? 'in FoxGame/DLC/PCConsole' : 'directory not created yet'}
        />
        <Stat
          label="Custom .UPK Packages"
          value={totalUpks}
          hint="UE3 v841 / licensee 2"
        />
        <Stat
          label="Servers Mounted"
          value={`${mountedServers.length} / ${runningServers.length}`}
          tone={unmountedCount > 0 ? 'warn' : 'good'}
          hint={unmountedCount > 0 ? `${unmountedCount} waiting for restart` : 'all running servers current'}
        />
        <Stat
          label="Main Server Sync"
          value={data.connected_to_main ? 'Connected' : 'Offline'}
          tone={data.connected_to_main && data.remote_control ? 'good' : 'warn'}
          hint={data.remote_control ? 'accepts dlc_apply pushes' : 'remote control off'}
        />
      </div>

      <Card title="Node DLC Directory">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="flex items-center gap-2 text-slate-300">
            <FolderOpen size={15} className="text-emerald-400" />
            <span className="mono break-all">{data.dlc_root || '(not configured)'}</span>
          </div>
          <Pill color={data.exists ? 'green' : 'gray'}>
            {data.exists ? 'Directory present' : 'Not created yet'}
          </Pill>
        </div>
      </Card>

      {bundleEntries.length === 0 ? (
        <Card title="Installed DLC Bundles">
          <div className="py-6 text-center text-sm text-slate-500">
            No custom DLC bundles are installed under FoxGame/DLC/PCConsole on this node.
          </div>
        </Card>
      ) : (
        bundleEntries.map(([bundleDir, b]) => (
          <Card
            key={bundleDir}
            title={`${b.name || bundleDir} (${bundleDir})`}
            actions={(
              <div className="flex flex-wrap items-center gap-2">
                {b.version && <Pill color="sky">v{b.version}</Pill>}
                <Pill color="green">{fmtBytes(b.total_bytes || 0)}</Pill>
              </div>
            )}
          >
            <div className="space-y-4 text-xs">
              <div className="grid gap-2 md:grid-cols-3">
                <div>
                  <div className="text-slate-500">DLC ID</div>
                  <div className="mono text-slate-200">{b.dlc_id || bundleDir.toLowerCase()}</div>
                </div>
                <div>
                  <div className="text-slate-500">Pack SHA-256</div>
                  <div className="mono truncate text-slate-200" title={b.pack_sha256 || ''}>
                    {b.pack_sha256 || '(untracked manual folder)'}
                  </div>
                </div>
                <div>
                  <div className="text-slate-500">Installed</div>
                  <div className="text-slate-200">{b.installed_at ? fmtTime(b.installed_at) : '-'}</div>
                </div>
              </div>

              {(b.upk_details || []).length > 0 && (
                <div>
                  <div className="mb-1.5 font-semibold uppercase tracking-wider text-slate-500">Mounted UE3 Packages & GUIDs</div>
                  <Table
                    rows={b.upk_details}
                    rowKey={(r) => r.name}
                    columns={[
                      { label: 'Package', render: (r) => <span className="mono font-medium text-slate-200">{r.name}</span> },
                      { label: 'UE3 Version', render: (r) => <Pill color={r.version === 841 && r.licensee === 2 ? 'green' : 'red'}>{r.version}/{r.licensee}</Pill> },
                      { label: 'Package GUID (MasterMap)', render: (r) => <span className="mono text-emerald-300">{r.guid}</span> },
                      { label: 'Size', className: 'text-right', render: (r) => fmtBytes(r.size) },
                    ]}
                  />
                </div>
              )}

              {(b.files || []).length > 0 && (
                <div>
                  <div className="mb-1.5 font-semibold uppercase tracking-wider text-slate-500">Staged Files ({b.files.length})</div>
                  <Table
                    rows={b.files}
                    rowKey={(r) => r.name}
                    columns={[
                      { label: 'File', render: (r) => <span className="mono text-slate-200">{r.name}</span> },
                      { label: 'SHA-256', render: (r) => <span className="mono text-slate-400">{r.sha256 ? `${r.sha256.slice(0, 16)}...` : '-'}</span> },
                      { label: 'Size', className: 'text-right', render: (r) => fmtBytes(r.size) },
                    ]}
                  />
                </div>
              )}
            </div>
          </Card>
        ))
      )}

      <Card
        title="Game Server DLC Mount Verification"
        actions={runningServers.length > 0 && unmountedCount > 0 && (
          <Button
            size="sm"
            variant="warn"
            icon={RotateCcw}
            busy={busy === 'reload-now'}
            disabled={!owner}
            onClick={() => {
              if (window.confirm('Restart all game servers immediately (including active matches) to mount the latest DLC?')) {
                act('reload-now', () => api.post('/dlc/reload', { mode: 'now' }), (r) => `Restarted ${(r.restarted || []).length} server(s).`);
              }
            }}
          >
            Force restart all now
          </Button>
        )}
      >
        <Table
          rows={servers}
          rowKey={(r) => r.key}
          empty="No game server slots configured on this node."
          columns={[
            { label: 'Server', render: (r) => <span className="font-medium text-slate-200">{r.name}</span> },
            { label: 'Port', render: (r) => <span className="mono text-slate-400">UDP {r.port}</span> },
            { label: 'Map / Mode', render: (r) => <span className="text-slate-300">{r.map} ({r.mode})</span> },
            { label: 'Players', render: (r) => <span className="text-slate-300">{r.players} human(s), {r.bots} bot(s)</span> },
            { label: 'Process Booted', render: (r) => <span className="text-slate-400">{r.booted ? fmtTime(r.booted) : '-'}</span> },
            {
              label: 'DLC State',
              render: (r) => {
                if (r.state !== 'running') return <Pill color="gray">{r.state}</Pill>;
                if (r.mounted) {
                  return <Pill color="green"><CheckCircle2 size={12} /> MasterMap Mounted</Pill>;
                }
                if (r.mastermap_missing?.length) {
                  return (
                    <Pill color="amber" title={r.mount_reason || ''}>
                      <AlertTriangle size={12} /> Not in MasterMap
                    </Pill>
                  );
                }
                return (
                  <Pill color="amber" title={r.mount_reason || ''}>
                    <AlertTriangle size={12} /> Restart needed
                  </Pill>
                );
              },
            },
            {
              label: 'MasterMap Packages',
              render: (r) => {
                if (r.state !== 'running') return <span className="text-slate-500">-</span>;
                const missing = r.mastermap_missing || [];
                const present = Object.entries(r.mastermap || {});
                if (!missing.length && !present.length && !(data.required_packages || []).length) {
                  return <span className="text-slate-500">no custom DLC</span>;
                }
                if (missing.length) {
                  return (
                    <span className="mono text-amber-300" title={r.mount_reason || ''}>
                      missing {missing.join(', ')}
                    </span>
                  );
                }
                return (
                  <span className="mono text-emerald-300">
                    {present.map(([name, info]) => `${name}(${info.object_count || info.net_objects || '?'})`).join(', ') || 'ok'}
                  </span>
                );
              },
            },
            {
              label: '',
              className: 'text-right',
              render: (r) => (
                <Button
                  size="sm"
                  variant="ghost"
                  icon={RotateCcw}
                  disabled={!owner || busy === `slot-${r.key}`}
                  busy={busy === `slot-${r.key}`}
                  onClick={() => act(`slot-${r.key}`, () => api.post(`/servers/${encodeURIComponent(r.key)}/restart`), `Restarting ${r.name}...`)}
                >
                  Restart
                </Button>
              ),
            },
          ]}
        />
      </Card>
    </>
  );
}
