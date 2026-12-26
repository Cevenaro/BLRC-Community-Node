import { useEffect, useState } from 'react';
import { Cog, KeyRound, Save, Server } from 'lucide-react';
import { api, errMsg } from '../api';
import { Banner, Button, Card, Field, Input, PageHeader, Pill, Spinner, Toggle } from '../components/ui';

export default function Settings() {
  const [form, setForm] = useState(null);
  const [busy, setBusy] = useState('');
  const [msg, setMsg] = useState(null);
  const [pw, setPw] = useState({ current_password: '', new_password: '', confirm_password: '' });

  useEffect(() => {
    api.get('/settings').then((d) => {
      setForm({
        name: d.name || '',
        region: d.region || '',
        public_host: d.public_host || '',
        main_server: d.main_server || 'ws://127.0.0.1:9010/node',
        max_servers: d.max_servers ?? 4,
        boot_concurrency: d.boot_concurrency ?? 0,
        port_start: d.port_start ?? 7777,
        port_end: d.port_end ?? 7790,
        tier: d.tier || 'community',
        remote_control: !!d.remote_control,
        turn: d.turn || { enabled: false, running: false, port: 3478, relay_begin: 49152, relay_end: 49216, error: '' },
      });
    }).catch((e) => setMsg({ tone: 'red', text: errMsg(e) }));
  }, []);

  const set = (k, v) => setForm((prev) => ({ ...prev, [k]: v }));

  const saveNode = async (e) => {
    e?.preventDefault();
    setBusy('node');
    setMsg(null);
    try {
      const d = await api.put('/settings', {
        name: form.name,
        region: form.region,
        public_host: form.public_host,
        main_server: form.main_server,
        max_servers: Number(form.max_servers),
        boot_concurrency: Number(form.boot_concurrency),
        port_start: Number(form.port_start),
        port_end: Number(form.port_end),
      });
      setForm((prev) => ({
        ...prev,
        name: d.name,
        region: d.region,
        public_host: d.public_host,
        main_server: d.main_server,
        max_servers: d.max_servers,
        boot_concurrency: d.boot_concurrency,
        port_start: d.port_start,
        port_end: d.port_end,
      }));
      setMsg(d.identity_error
        ? { tone: 'amber', text: `Main Server did not accept the change (${d.identity_error}). This node keeps the values stored there.` }
        : { tone: 'green', text: 'Node identity, Main Server URL, and capacity saved to config.toml.' });
    } catch (err) {
      setMsg({ tone: 'red', text: errMsg(err) });
    } finally {
      setBusy('');
    }
  };

  const saveRemote = async (enabled) => {
    const prev = form.remote_control;
    set('remote_control', enabled);
    setBusy('remote');
    setMsg(null);
    try {
      const d = await api.put('/settings', { remote_control: enabled });
      set('remote_control', !!d.remote_control);
      setMsg({
        tone: 'sky',
        text: d.remote_control
          ? 'Opt-in enabled: Main Server operators can change maps/modes/settings, kick players, and reset matches on existing slots (they still cannot spawn or delete instances).'
          : 'Opt-in disabled: Main Server can list this node in the browser, while all remote management orders are refused.',
      });
    } catch (err) {
      set('remote_control', prev);
      setMsg({ tone: 'red', text: errMsg(err) });
    } finally {
      setBusy('');
    }
  };

  const saveTurn = async (enabled) => {
    const prev = form.turn;
    set('turn', { ...prev, enabled, error: '' });
    setBusy('turn');
    setMsg(null);
    try {
      const d = await api.put('/settings', { turn_enabled: enabled });
      set('turn', d.turn);
      const relay = d.turn || {};
      if (relay.error) {
        setMsg({ tone: 'red', text: relay.error });
      } else if (relay.running) {
        setMsg({
          tone: 'green',
          text: `Relay is up on UDP ${relay.port}, forwarding ${relay.relay_begin}–${relay.relay_end}. Players reach it through ${relay.public_host || 'the public host'}.`,
        });
      } else {
        setMsg({ tone: 'sky', text: 'Player-match relay is off. Dedicated servers are unchanged.' });
      }
    } catch (err) {
      set('turn', prev);
      setMsg({ tone: 'red', text: errMsg(err) });
    } finally {
      setBusy('');
    }
  };

  const changePassword = async (e) => {
    e.preventDefault();
    if (pw.new_password !== pw.confirm_password) {
      setMsg({ tone: 'red', text: 'New password and confirmation do not match.' });
      return;
    }
    setBusy('password');
    setMsg(null);
    try {
      await api.post('/auth/password', {
        current_password: pw.current_password,
        new_password: pw.new_password,
      });
      setPw({ current_password: '', new_password: '', confirm_password: '' });
      setMsg({ tone: 'green', text: 'Owner password updated. Other open sessions were signed out.' });
    } catch (err) {
      setMsg({ tone: 'red', text: errMsg(err) });
    } finally {
      setBusy('');
    }
  };

  return (
    <>
      <PageHeader
        icon={Cog}
        title="Settings"
        subtitle="Node identity, Main Server endpoint, slot limits, opt-in remote control, and local panel security."
        actions={form && (
          <Pill color={form.tier === 'official' ? 'green' : 'sky'}>
            {form.tier === 'official' ? '[OFFICIAL] tier' : '[COMMUNITY] tier'}
          </Pill>
        )}
      />
      {msg && <Banner tone={msg.tone}>{msg.text}</Banner>}

      {!form ? <Spinner /> : (
        <>
          <Card
            title="Node identity & capacity"
            actions={(
              <Button variant="primary" size="sm" icon={Save} busy={busy === 'node'} onClick={saveNode}>
                Save node settings
              </Button>
            )}
          >
            <form onSubmit={saveNode} className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
              <Field label="Node name" hint="Shown in Main Server and server owner column">
                <Input value={form.name} onChange={(e) => set('name', e.target.value)} />
              </Field>
              <Field label="Region" hint="Short code such as US, EU, AU">
                <Input value={form.region} placeholder="US" onChange={(e) => set('region', e.target.value)} />
              </Field>
              <Field label="Public host" hint="IP or DNS address game clients connect to">
                <Input value={form.public_host} placeholder="127.0.0.1" onChange={(e) => set('public_host', e.target.value)} />
              </Field>
              <Field label="Main Server URL" hint="Node WebSocket API (ws:// or wss://)">
                <Input value={form.main_server} placeholder="ws://127.0.0.1:9010/node" onChange={(e) => set('main_server', e.target.value)} />
              </Field>
              <Field label="Max server instances" hint="Ceiling for persistent + local slots on this machine">
                <Input type="number" min={1} max={64} value={form.max_servers} onChange={(e) => set('max_servers', e.target.value)} />
              </Field>
              <Field label="Boot concurrency" hint="Wine recommended: 2–3 simultaneous boots (0 = no limit)">
                <Input type="number" min={0} max={32} value={form.boot_concurrency} onChange={(e) => set('boot_concurrency', e.target.value)} />
              </Field>
              <div className="grid grid-cols-2 gap-2">
                <Field label="UDP port start" hint="First game port">
                  <Input type="number" min={1024} max={65535} value={form.port_start} onChange={(e) => set('port_start', e.target.value)} />
                </Field>
                <Field label="UDP port end" hint="Last game port">
                  <Input type="number" min={1024} max={65535} value={form.port_end} onChange={(e) => set('port_end', e.target.value)} />
                </Field>
              </div>
            </form>
            <p className="mt-3 flex items-center gap-1.5 text-xs text-slate-500">
              <Server size={13} />
              Running game servers stay online when you save. Name, region and public host are shared with Main Server: an edit here or there updates both.
            </p>
          </Card>

          <Card title="Player-match relay">
            <Toggle
              checked={!!form.turn.enabled}
              disabled={!!busy}
              onChange={saveTurn}
              label="Relay player-hosted matches from this node"
            />
            <p className="mt-2.5 text-xs text-slate-400">
              Off until you turn it on. Dedicated games stay up. The relay listens on UDP {form.turn.port} and carries matches on UDP {form.turn.relay_begin}–{form.turn.relay_end}. Those ports have to be reachable on {form.turn.public_host || 'the public host'}.
            </p>
            {form.turn.running && (
              <p className="mt-2 text-xs text-emerald-400">Listening on UDP {form.turn.port}.</p>
            )}
            {form.turn.error && <p className="mt-2 text-xs text-red-400">{form.turn.error}</p>}
          </Card>

          <Card title="Main Server remote control (opt-in)">
            <Toggle
              checked={form.remote_control}
              disabled={!!busy}
              onChange={saveRemote}
              label="Allow Main Server remote control of existing servers"
            />
            <p className="mt-2.5 text-xs text-slate-400">
              Community nodes default to <b>off</b> (opt-in); official nodes default to <b>on</b>. When enabled, Main Server operators can change maps, game modes, match settings, kick players, and reset matches on slots this node already runs — Main Server can <b>never</b> spin up new server instances or delete your slots.
            </p>
          </Card>

          <Card title="Panel owner password">
            <form onSubmit={changePassword} className="grid items-end gap-3 sm:grid-cols-3">
              <Field label="Current password">
                <Input
                  type="password"
                  autoComplete="current-password"
                  value={pw.current_password}
                  onChange={(e) => setPw({ ...pw, current_password: e.target.value })}
                />
              </Field>
              <Field label="New password" hint="At least 8 characters">
                <Input
                  type="password"
                  autoComplete="new-password"
                  value={pw.new_password}
                  onChange={(e) => setPw({ ...pw, new_password: e.target.value })}
                />
              </Field>
              <Field label="Confirm new password">
                <Input
                  type="password"
                  autoComplete="new-password"
                  value={pw.confirm_password}
                  onChange={(e) => setPw({ ...pw, confirm_password: e.target.value })}
                />
              </Field>
              <div className="sm:col-span-3 flex justify-end">
                <Button
                  type="submit"
                  variant="primary"
                  size="sm"
                  icon={KeyRound}
                  busy={busy === 'password'}
                  disabled={!pw.current_password || pw.new_password.length < 8}
                >
                  Update password
                </Button>
              </div>
            </form>
          </Card>
        </>
      )}
    </>
  );
}
