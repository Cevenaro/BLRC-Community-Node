import { useEffect, useMemo, useState } from 'react';
import {
  FastForward, Gamepad2, Play, Plus, RotateCcw, SlidersHorizontal, Square, Trash2, UserX,
} from 'lucide-react';
import { api, errMsg } from '../api';
import { useApi } from '../hooks';
import {
  Banner, Button, Card, Field, Input, Modal, PageHeader, Pill, Spinner, StatePill, Table, fmtBytes, fmtDuration,
} from '../components/ui';
import RotationBuilder, { normalizeRotationSpec } from '../components/RotationBuilder';
import { BotFields, BotHint, BotStatus, validBotSettings } from '../components/BotSettings';
import MutatorSettings, { LobbyColumns, MutatorBadges, RawLobbyJson } from '../components/MutatorSettings';

const BLANK_SERVER = {
  name: '',
  map: 'HeloDeck',
  mode: 'TDM',
  maps: ['HeloDeck'],
  modes: ['TDM'],
  repeat_maps: true,
  repeat_modes: true,
  max_players: 16,
  bots: 0,
  min_players: 0,
  playlist: '',
  goal_score: 0,
  time_limit: 0,
  min_level: 0,
  max_level: 0,
  password: '',
  port: 0,
  mutators: {},
  match_mutators: [],
  shuffle: false,
};

function prepared(form, catalog) {
  const norm = normalizeRotationSpec(form, catalog);
  return {
    ...norm,
    name: (norm.name || '').trim(),
    min_players: Math.max(0, Number(norm.min_players || 0)),
  };
}

// Settings that only make sense together: the playlist, and where it is now.
const ROTATION = ['map', 'mode', 'maps', 'modes', 'map_index', 'mode_index', 'repeat_maps', 'repeat_modes', 'playlist',
  'match_mutators', 'shuffle'];

// Only what was edited. The rotation of a running server moves on while the editor is open.
function changes(next, initial, catalog) {
  const before = prepared(initial, catalog);
  const differs = (k, a, b) => JSON.stringify(a[k]) !== JSON.stringify(b[k]);
  const edited = Object.keys(next).filter((k) => differs(k, next, before));
  const known = (catalog.map_catalog || catalog.maps).flatMap((m) => [m.package || m, m.name]);
  // Also when the editor left out a saved map that does not exist any more.
  const rotation = edited.some((k) => k === 'mods' || ROTATION.includes(k))
    || initial.maps.some((name) => !known.some((k) => k?.toLowerCase() === name.toLowerCase()));
  const keys = rotation ? [...new Set([...edited, ...ROTATION])] : edited;
  return Object.fromEntries(keys.map((k) => [k, next[k]]));
}

function FlowBadge({ row }) {
  if (row.state !== 'running') return <span className="text-xs text-slate-500">—</span>;
  const gs = row.game_status;
  if (gs === 1) {
    const waiting = !row.countdown_started && (row.players || 0) < (row.min_to_start ?? 2);
    return (
      <div className="space-y-0.5 text-xs">
        <div className="flex flex-wrap items-center gap-1">
          <Pill color="sky">Intermission</Pill>
          {row.countdown_started ? (
            <Pill color="green">Streaming next</Pill>
          ) : (
            <span className="tabular-nums text-slate-300">
              {row.menu_time != null ? `${row.menu_time}s` : ''}
            </span>
          )}
        </div>
        <div className="text-slate-400">
          {waiting
            ? `Needs ${row.min_to_start ?? 2} player${(row.min_to_start ?? 2) === 1 ? '' : 's'} (min=${row.min_to_start ?? 2})`
            : `Min ${row.min_to_start ?? 2} met`}
          {row.next_map_name ? ` · Next: ${row.next_map_name}` : ''}
        </div>
      </div>
    );
  }
  if (gs === 2) {
    return (
      <div className="space-y-0.5 text-xs">
        <Pill color="purple">Pre-game lobby</Pill>
        <div className="text-slate-400">{row.level || row.map}</div>
      </div>
    );
  }
  if (gs === 3) {
    return (
      <div className="space-y-0.5 text-xs">
        <Pill color="green">In match</Pill>
        <div className="text-slate-400">
          Streamed: {row.level || row.map}
          {row.last_transition ? ` (${row.last_transition})` : ''}
        </div>
      </div>
    );
  }
  if (gs === 4) {
    return (
      <div className="space-y-0.5 text-xs">
        <Pill color="amber">Round end</Pill>
        <div className="text-slate-400">After-action / unloading {row.level || ''}</div>
      </div>
    );
  }
  return (
    <div className="space-y-0.5 text-xs text-slate-400">
      <div>{row.world || 'FoxEntry'}</div>
      {row.level ? <div>Streamed: {row.level}</div> : null}
    </div>
  );
}

function ServerEditor({ live, activeDifficulty, creating, onClose, onSaved }) {
  const [catalog, setCatalog] = useState(null);
  const [all, setAll] = useState(null);
  const [maxServers, setMaxServers] = useState(16);
  const [form, setForm] = useState(null);
  const [initial, setInitial] = useState(null);
  const [busy, setBusy] = useState(false);
  const [confirmDel, setConfirmDel] = useState(false);
  const [jsonDraft, setJsonDraft] = useState(false);
  const [msg, setMsg] = useState(null);

  useEffect(() => {
    Promise.all([api.get('/catalog'), api.get('/rotation')]).then(([c, r]) => {
      setCatalog(c);
      const servers = r.servers || [];
      setAll(servers);
      if (r.max_servers) setMaxServers(r.max_servers);
      if (creating) {
        setForm({ ...BLANK_SERVER, name: `Server ${servers.length + 1}`, bot_difficulty: 'hard' });
        return;
      }
      const found = servers.find((s) => s.name === live.name);
      const seed = found || {
        ...BLANK_SERVER,
        name: live.name,
        map: live.map || 'HeloDeck',
        mode: live.mode || 'TDM',
        maps: live.maps?.length ? live.maps : [live.map || 'HeloDeck'],
        modes: live.modes?.length ? live.modes : [live.mode || 'TDM'],
        max_players: live.max_players || 16,
        min_players: live.min_players || 0,
        playlist: live.playlist || '',
        port: live.port || 0,
      };
      const original = {
        ...BLANK_SERVER,
        ...seed,
        bots: found?.bots ?? live.configured_bots ?? '',
        bot_difficulty: found?.bot_difficulty ?? live.bot_difficulty ?? undefined,
        maps: seed.maps?.length ? seed.maps : [seed.map || 'HeloDeck'],
        modes: seed.modes?.length ? seed.modes : [seed.mode || 'TDM'],
        repeat_maps: seed.repeat_maps !== false,
        repeat_modes: seed.repeat_modes !== false,
      };
      setInitial(original);
      setForm(original);
    }).catch((e) => setMsg({ tone: 'red', text: errMsg(e) }));
  }, [live, creating]);

  const set = (k, v) => setForm({ ...form, [k]: v });

  const save = async () => {
    const next = prepared(form, catalog);
    if (!next.name) {
      setMsg({ tone: 'red', text: 'Enter a server title.' });
      return;
    }
    setBusy(true);
    setMsg(null);
    try {
      const { result } = await api.put('/servers', creating
        ? { server: next }
        : { name: initial.name, server: changes(next, initial, catalog) });
      const text = {
        waiting: `Saved. ${next.name} waits for a free place, this node is full.`,
        started: `Started ${next.name} in persistent FoxEntry.`,
        restarted: `Saved — restarting ${next.name} because launch URL options changed.`,
        updated: initial?.bot_difficulty !== next.bot_difficulty
          ? 'Saved — bot difficulty changes take effect next match.'
          : `Applied live to ${next.name} in FoxEntry (no restart needed).`,
        unchanged: 'No changes to save.',
      }[result];
      onSaved({ tone: 'green', text });
      onClose();
    } catch (e) {
      setMsg({ tone: 'red', text: errMsg(e) });
    } finally {
      setBusy(false);
    }
  };

  const removePersistent = async () => {
    setBusy(true);
    setMsg(null);
    try {
      if (live?.key) {
        await api.del(`/servers/${live.key}`);
      } else {
        await api.del(`/servers/waiting?name=${encodeURIComponent(live.name)}`);
      }
      onSaved({ tone: 'amber', text: `Deleted persistent server ${live.name}.` });
      onClose();
    } catch (e) {
      setMsg({ tone: 'red', text: errMsg(e) });
    } finally {
      setBusy(false);
    }
  };

  const activeModeObj = catalog?.modes?.find((g) => g.value === (form?.modes?.[0] || form?.mode));

  return (
    <Modal
      open
      full
      title={creating ? 'Add persistent game server' : `Customise ${live.name}`}
      onClose={onClose}
      footer={(
        <div className="flex w-full items-center justify-between gap-2">
          <div>
            {!creating && (
              confirmDel ? (
                <div className="flex items-center gap-2">
                  <span className="text-xs text-red-300">Delete slot permanently?</span>
                  <Button size="sm" variant="danger" busy={busy} onClick={removePersistent}>Confirm delete</Button>
                  <Button size="sm" onClick={() => setConfirmDel(false)}>Cancel</Button>
                </div>
              ) : (
                <Button size="sm" variant="danger" icon={Trash2} disabled={busy} onClick={() => setConfirmDel(true)}>
                  Delete server
                </Button>
              )
            )}
          </div>
          <div className="flex gap-2">
            <Button onClick={onClose}>Close</Button>
            <Button variant="primary" busy={busy} disabled={!form || jsonDraft || !validBotSettings(form)} onClick={save}>
              {creating ? 'Create & start' : 'Apply'}
            </Button>
          </div>
        </div>
      )}
    >
      {msg && <Banner tone={msg.tone} className="mb-3">{msg.text}</Banner>}
      {creating && all && all.length >= maxServers && (
        <Banner tone="amber" className="mb-3">
          This node already has {all.length} / {maxServers} persistent servers. Increase Max servers in Settings first.
        </Banner>
      )}
      {!form || !catalog ? <Spinner /> : (
        <LobbyColumns
          json={<RawLobbyJson form={form} onChange={setForm} onDraft={setJsonDraft} hidden={['upcoming']} />}
          mutators={<MutatorSettings panel value={form.mutators} onChange={(v) => set('mutators', v)} />}
        >
          <p className="text-xs text-slate-400">
            Servers boot persistent <b>FoxEntry</b> and stream maps without disconnecting players. Editing maps, gametypes, loop, or min players applies <b>live</b>; changing max agents, bot count, score/time limits, password, or engine playlist restarts that slot.
          </p>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Title (Main Server adds [OFFICIAL] / [COMMUNITY])">
              <Input value={form.name} onChange={(e) => set('name', e.target.value)} />
            </Field>
            <Field label="Password" hint="Empty = public">
              <Input value={form.password || ''} onChange={(e) => set('password', e.target.value)} />
            </Field>
          </div>

          <RotationBuilder form={form} onChange={setForm} catalog={catalog} />

          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            <Field
              label="Min players to start"
              hint="0 = default (2p), 1 = solo"
            >
              <Input
                type="number"
                min={0}
                max={16}
                value={form.min_players ?? 0}
                onChange={(e) => set('min_players', Number(e.target.value))}
              />
            </Field>
            <Field label="Max agents">
              <Input type="number" min={1} max={32} value={form.max_players || 16} onChange={(e) => set('max_players', Number(e.target.value))} />
            </Field>
            <BotFields form={form} set={set} />
            <Field
              label="Time limit (min)"
              hint={activeModeObj ? `0 = default (${activeModeObj.default_time_limit || 0}m)` : '0 = mode default'}
            >
              <Input type="number" min={0} value={form.time_limit || 0} onChange={(e) => set('time_limit', Number(e.target.value))} />
            </Field>
            <Field
              label="Goal score"
              hint={activeModeObj ? `0 = default (${activeModeObj.default_goal_score || 'obj'})` : '0 = mode default'}
            >
              <Input type="number" min={0} value={form.goal_score || 0} onChange={(e) => set('goal_score', Number(e.target.value))} />
            </Field>
            <Field label="Min level">
              <Input type="number" min={0} value={form.min_level || 0} onChange={(e) => set('min_level', Number(e.target.value))} />
            </Field>
            <Field label="Max level">
              <Input type="number" min={0} value={form.max_level || 0} onChange={(e) => set('max_level', Number(e.target.value))} />
            </Field>
          </div>
          {!creating && initial?.bot_difficulty !== undefined && <BotStatus saved={initial?.bot_difficulty} active={activeDifficulty} />}
          {form.bot_difficulty !== undefined && <BotHint />}
        </LobbyColumns>
      )}
    </Modal>
  );
}

export default function Servers() {
  const { data, error, loading, reload } = useApi('/servers', { interval: 3000 });
  const [selectedKey, setSelectedKey] = useState(null);
  const [editing, setEditing] = useState(null);
  const [creating, setCreating] = useState(false);
  const [confirm, setConfirm] = useState(null);
  const [deleteTarget, setDeleteTarget] = useState(null);
  const [kickTarget, setKickTarget] = useState(null);
  const [kickReason, setKickReason] = useState('Kicked by node owner');
  const [busy, setBusy] = useState('');
  const [msg, setMsg] = useState(null);

  const rows = data?.servers || [];
  const waiting = data?.waiting || [];
  const selected = rows.find((r) => r.key === selectedKey) || null;

  const log = useMemo(() => {
    const text = data?.log || '';
    if (!selected) return text;
    const name = selected.name || '';
    const lines = text.split('\n').filter((line) => !name || line.includes(name) || line.includes(String(selected.port)));
    return lines.length ? lines.join('\n') : text;
  }, [data, selected]);

  const act = async (server, action, extra = {}) => {
    setConfirm(null);
    setBusy(`${server.key}:${action}`);
    setMsg(null);
    try {
      const res = await api.post(`/servers/${server.key}/${action}`, extra);
      if (action === 'reset-match') {
        setMsg({
          tone: 'green',
          text: res.mode === 'intermission'
            ? `${server.name}: match reset to FoxEntry intermission (players stayed connected).`
            : `${server.name}: process restarting on UDP ${server.port}.`,
        });
      } else {
        setMsg({
          tone: 'sky',
          text: action === 'stop'
            ? `${server.name} is stopping.`
            : `${server.name} is restarting. The match on UDP ${server.port} ends.`,
        });
      }
      await reload();
    } catch (e) {
      setMsg({ tone: 'red', text: errMsg(e) });
    } finally {
      setBusy('');
    }
  };

  const doDelete = async () => {
    const { name } = deleteTarget;
    setBusy(`${name}:delete`);
    setMsg(null);
    try {
      await api.del(`/servers/waiting?name=${encodeURIComponent(name)}`);
      setMsg({ tone: 'amber', text: `Deleted ${name}.` });
      await reload();
    } catch (e) {
      setMsg({ tone: 'red', text: errMsg(e) });
    } finally {
      setDeleteTarget(null);
      setBusy('');
    }
  };

  const startWaiting = async ({ name }) => {
    setBusy(`${name}:start`);
    setMsg(null);
    try {
      await api.put('/servers', { name, server: {} });
      setMsg({ tone: 'sky', text: `${name} is starting.` });
      await reload();
    } catch (e) {
      setMsg({ tone: 'red', text: errMsg(e) });
    } finally {
      setBusy('');
    }
  };

  const doKick = async () => {
    if (!kickTarget) return;
    const { server, player } = kickTarget;
    setBusy(`${server.key}:kick:${player.player_id}`);
    setMsg(null);
    try {
      await api.post(`/servers/${server.key}/kick`, {
        player_id: player.player_id,
        user_id: player.user_id,
        reason: kickReason,
      });
      setKickTarget(null);
      setMsg({ tone: 'green', text: `Kicked ${player.name || player.player_id} from ${server.name}.` });
      await reload();
    } catch (e) {
      setMsg({ tone: 'red', text: errMsg(e) });
    } finally {
      setBusy('');
    }
  };

  if (loading && !data) return <Spinner />;
  if (!data) return <Banner tone="red">{error || 'Could not load game servers'}</Banner>;

  const full = rows.length >= (data.max_servers || 99);
  const tagPrefix = data.tier === 'official' ? '[OFFICIAL]' : '[COMMUNITY]';

  return (
    <>
      <PageHeader
        icon={Gamepad2}
        title="Game servers"
        subtitle={`Persistent FoxEntry instances on this node (${rows.length} / ${data.max_servers ?? '-'} slots). Browser tag: ${tagPrefix}.`}
        actions={(
          <Button
            variant="primary"
            icon={Plus}
            disabled={rows.length + waiting.length >= (data.max_servers || 99)}
            onClick={() => setCreating(true)}
          >
            Add server
          </Button>
        )}
      />
      {msg && <Banner tone={msg.tone}>{msg.text}</Banner>}
      {error && <Banner tone="amber">{error}</Banner>}

      <Card bodyClass="p-0">
        <Table
          rows={rows}
          rowKey={(r) => r.key}
          empty="No game servers on this node. Click Add server to create your first persistent FoxEntry slot."
          columns={[
            {
              label: 'Server',
              render: (r) => (
                <div>
                  <button
                    type="button"
                    className="text-left font-medium text-slate-100 hover:text-emerald-300"
                    onClick={() => setSelectedKey(selectedKey === r.key ? null : r.key)}
                  >
                    <span className="mr-1.5 text-xs font-semibold text-emerald-400">{tagPrefix}</span>
                    {r.name}
                  </button>
                  <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-xs text-slate-500">
                    <span className="mono">UDP {r.port}</span>
                    {r.playlist ? <span>· playlist {r.playlist}</span> : <span>· {r.maps?.length || 1} map(s)</span>}
                    {r.min_players ? <span>· min {r.min_players}p</span> : null}
                  </div>
                  {r.unapproved_maps?.length ? (
                    <Pill color="amber" className="mt-1" title={`Not approved on the web app: ${r.unapproved_maps.join(', ')}. This server is not listed in the in-game browser.`}>
                      This PC only
                    </Pill>
                  ) : null}
                  <MutatorBadges active={r.mutators_active} />
                </div>
              ),
            },
            {
              label: 'Map / Mode',
              render: (r) => (
                <div>
                  <div className="font-medium text-slate-200">
                    {r.map} <Pill color="sky" className="ml-1">{r.mode}</Pill>
                  </div>
                  <div className="text-xs text-slate-500">
                    World: {r.world || 'FoxEntry'}
                  </div>
                </div>
              ),
            },
            {
              label: 'FoxEntry lifecycle',
              render: (r) => <FlowBadge row={r} />,
            },
            {
              label: 'Players',
              render: (r) => (
                <div className="space-y-1">
                  <div className="tabular-nums">
                    {r.players ?? 0} / {r.max_players ?? '-'}
                    {r.bots ? <span className="text-xs text-slate-500"> · {r.bots} bots</span> : null}
                  </div>
                  <BotStatus saved={r.bot_difficulty} active={r.active_bot_difficulty} />
                  {(r.player_list || []).map((p) => (
                    <div key={p.player_id} className="flex items-center gap-1.5 text-xs text-slate-300">
                      <span className="truncate max-w-[9rem]" title={`User ${p.user_id} · Team ${p.team}`}>
                        {p.name || `#${p.player_id}`}
                      </span>
                      <span className="text-slate-500 tabular-nums">({p.kills ?? 0}/{p.deaths ?? 0})</span>
                      <button
                        type="button"
                        title="Kick player"
                        className="text-slate-500 hover:text-red-300"
                        onClick={() => setKickTarget({ server: r, player: p })}
                      >
                        <UserX size={13} />
                      </button>
                    </div>
                  ))}
                </div>
              ),
            },
            {
              label: 'Health',
              render: (r) => (
                <div className="space-y-0.5 text-xs">
                  <div className="flex items-center gap-1.5">
                    <StatePill state={r.state} />
                    {r.stale && <Pill color="amber">stale</Pill>}
                  </div>
                  <div className="tabular-nums text-slate-400">
                    {r.rss ? fmtBytes(r.rss) : '-'} · {fmtDuration(r.uptime)}
                    {r.crashes ? <span className="text-amber-300"> · {r.crashes} crash</span> : ''}
                  </div>
                </div>
              ),
            },
            {
              label: '',
              className: 'text-right',
              render: (r) => (
                <div className="flex flex-wrap justify-end gap-1.5">
                  <Button size="sm" icon={SlidersHorizontal} onClick={() => setEditing(r)}>
                    Customise
                  </Button>
                  <Button
                    size="sm"
                    icon={FastForward}
                    disabled={!!busy || r.state !== 'running'}
                    busy={busy === `${r.key}:reset-match`}
                    onClick={() => setConfirm({ server: r, action: 'reset-match' })}
                    title="End current match without payout and return connected players to FoxEntry intermission"
                  >
                    Reset match
                  </Button>
                  <Button
                    size="sm"
                    icon={Square}
                    disabled={!!busy || r.state === 'stopped'}
                    onClick={() => setConfirm({ server: r, action: 'stop' })}
                  >
                    Stop
                  </Button>
                  <Button
                    size="sm"
                    variant="primary"
                    icon={RotateCcw}
                    disabled={!!busy}
                    busy={busy === `${r.key}:restart`}
                    onClick={() => setConfirm({ server: r, action: 'restart' })}
                  >
                    Restart
                  </Button>
                </div>
              ),
            },
          ]}
        />
      </Card>

      {waiting.length > 0 && (
        <Card title={`Not running (${waiting.length})`}>
          <p className="mb-3 text-xs text-slate-400">
            {full
              ? `This node runs at most ${data.max_servers} servers. Delete a server or raise Max servers in Settings to make room for these.`
              : 'These servers start with the next node start, or when you press Start.'}
          </p>
          <Table
            rows={waiting}
            rowKey={(r) => r.name}
            columns={[
              { label: 'Server', render: (r) => <span className="font-medium text-slate-100">{r.name}</span> },
              {
                label: 'Map / Mode',
                render: (r) => (
                  <span className="text-slate-200">{r.map} <Pill color="sky" className="ml-1">{r.mode}</Pill></span>
                ),
              },
              {
                label: '',
                className: 'text-right',
                render: (r) => (
                  <div className="flex flex-wrap justify-end gap-1.5">
                    <Button size="sm" icon={SlidersHorizontal} onClick={() => setEditing(r)}>Customise</Button>
                    {!full && (
                      <Button size="sm" variant="primary" icon={Play} disabled={!!busy} busy={busy === `${r.name}:start`}
                        onClick={() => startWaiting(r)}>
                        Start
                      </Button>
                    )}
                    <Button size="sm" variant="danger" icon={Trash2} disabled={!!busy} onClick={() => setDeleteTarget(r)}>
                      Delete
                    </Button>
                  </div>
                ),
              },
            ]}
          />
        </Card>
      )}

      <Card
        title={selected ? `${selected.name} log (click title again for full node log)` : 'Node log'}
        actions={selected && <Button size="sm" onClick={() => setSelectedKey(null)}>Show all</Button>}
      >
        <pre className="mono max-h-80 overflow-auto whitespace-pre-wrap text-xs text-slate-300">{log || '(empty)'}</pre>
      </Card>

      {(editing || creating) && (
        <ServerEditor
          live={editing}
          activeDifficulty={rows.find((r) => r.key === editing?.key)?.active_bot_difficulty}
          creating={creating}
          onClose={() => { setEditing(null); setCreating(false); }}
          onSaved={(banner) => {
            if (banner) setMsg(banner);
            reload();
          }}
        />
      )}

      <Modal
        open={!!confirm}
        title={
          confirm?.action === 'reset-match'
            ? `Reset match on ${confirm.server.name}?`
            : confirm?.action === 'stop'
              ? `Stop ${confirm?.server.name}?`
              : `Restart ${confirm?.server.name}?`
        }
        onClose={() => setConfirm(null)}
        footer={(
          <>
            <Button onClick={() => setConfirm(null)}>Cancel</Button>
            {confirm?.action === 'reset-match' ? (
              <>
                <Button onClick={() => act(confirm.server, 'reset-match', { hard: true })}>
                  Hard restart process
                </Button>
                <Button variant="primary" onClick={() => act(confirm.server, 'reset-match', { hard: false })}>
                  Reset to intermission
                </Button>
              </>
            ) : (
              <Button
                variant={confirm?.action === 'stop' ? 'danger' : 'primary'}
                onClick={() => act(confirm.server, confirm.action)}
              >
                {confirm?.action === 'stop' ? 'Stop' : 'Restart'}
              </Button>
            )}
          </>
        )}
      >
        <p className="text-sm text-slate-300">
          {confirm?.action === 'reset-match'
            ? 'Marks the current round aborted (unpaid) and triggers native FoxEntry round-end unloading so connected players stay on the server and return to intermission. Use Hard restart only if the process is stuck.'
            : confirm?.action === 'stop'
              ? 'Stops the BLR.exe process on this slot and disconnects any players. Use Delete inside Customise if you also want to remove it from persistent servers.'
              : 'Restarts the BLR.exe process on this port. Connected players are disconnected and the slot boots back into FoxEntry.'}
        </p>
      </Modal>

      <Modal
        open={!!deleteTarget}
        title={`Delete ${deleteTarget?.name}?`}
        onClose={() => setDeleteTarget(null)}
        footer={(
          <>
            <Button onClick={() => setDeleteTarget(null)}>Cancel</Button>
            <Button variant="danger" busy={busy.endsWith(':delete')} onClick={doDelete}>Delete</Button>
          </>
        )}
      >
        <p className="text-sm text-slate-300">
          Removes this server and its settings from the node. The running servers are not touched.
        </p>
      </Modal>

      <Modal
        open={!!kickTarget}
        title={kickTarget ? `Kick ${kickTarget.player.name || kickTarget.player.player_id}?` : 'Kick player'}
        onClose={() => setKickTarget(null)}
        footer={(
          <>
            <Button onClick={() => setKickTarget(null)}>Cancel</Button>
            <Button variant="danger" busy={busy.includes(':kick:')} onClick={doKick}>Kick</Button>
          </>
        )}
      >
        <div className="space-y-3">
          <p className="text-sm text-slate-300">
            Disconnects this player from <b>{kickTarget?.server?.name}</b> via <span className="mono">AccessControl.KickPlayer</span>.
          </p>
          <Field label="Reason">
            <Input value={kickReason} onChange={(e) => setKickReason(e.target.value)} />
          </Field>
        </div>
      </Modal>
    </>
  );
}
