import { useState } from 'react';
import { Link2 } from 'lucide-react';
import { api, errMsg } from '../api';
import { Banner, Button, Card, PageHeader, Spinner, fmtDuration } from '../components/ui';
import { useApi } from '../hooks';

function lockNote(info) {
  if (!info.locked) return '';
  if (info.connected) return 'This node is onboarded and connected to Main Server.';
  const minutes = Math.floor((info.down_seconds || 0) / 60);
  if (minutes < 1) return 'This node is onboarded. Main Server is unreachable right now. Request Onboarding stays off unless that lasts 10 minutes.';
  return `This node is onboarded. Main Server has been unreachable for ${minutes} minute${minutes === 1 ? '' : 's'}. Request Onboarding stays off until that reaches 10.`;
}

export default function Onboarding() {
  const { data: info, error, loading, setData } = useApi('/onboarding', { interval: 2000 });
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState(null);

  const request = async () => {
    setBusy(true);
    setMsg(null);
    try {
      const d = await api.post('/onboarding/request', {});
      setData(d);
      if (d.state === 'approved') {
        setMsg({ tone: 'green', text: 'Automatically onboarded and paired with Main Server.' });
      } else {
        setMsg({ tone: 'sky', text: `Onboarding request ${d.code} sent to Main Server.` });
      }
    } catch (e) {
      setMsg({ tone: 'red', text: errMsg(e) });
    } finally {
      setBusy(false);
    }
  };

  if (loading && !info) return <Spinner />;
  if (!info) return <Banner tone="red">{error || 'Could not load onboarding'}</Banner>;

  const locked = !!info.locked;
  const remainingText = info.expires_in ? fmtDuration(info.expires_in) : '48h';

  return (
    <>
      <PageHeader
        icon={Link2}
        title="Onboarding"
        subtitle="Pair this community node with Main Server so its game servers appear in the public server browser."
      />
      {error && <Banner tone="amber">{error}</Banner>}
      {msg && <Banner tone={msg.tone}>{msg.text}</Banner>}
      {info.state === 'approved' && (
        <Banner tone="green">
          Approved. This node authenticates using its local Ed25519 keypair (data/node.key) — no password or token is needed.
        </Banner>
      )}
      {info.state === 'error' && info.error && <Banner tone="red">{info.error}</Banner>}
      {info.state === 'waiting' && (
        <Banner tone="sky">
          Waiting for approval of code <b>{info.code}</b>. Requests stay valid on Main Server for up to 48 hours ({remainingText} left) — this node will connect automatically as soon as it is approved.
        </Banner>
      )}
      {info.onboarded && !locked && info.state !== 'waiting' && (
        <Banner tone="amber">Main Server has been unreachable for 10 minutes. You can request onboarding again if needed.</Banner>
      )}
      <Card title="Main Server">
        <p className="font-mono text-sm text-emerald-200">{info.main || info.default_main}</p>
        <p className="mt-3 text-xs text-slate-500">
          Players join your servers directly via <b>{info.public_host || 'your public IP / domain (set in Settings)'}</b>. The WebSocket address above is only the Main Server control &amp; ticket link.
        </p>
      </Card>
      <Card title="Pair" className={locked ? 'grayscale' : ''}>
        <p className="text-sm text-slate-300">This node&apos;s onboarding code</p>
        <p className="mt-1 font-mono text-2xl tracking-widest text-emerald-300">{info.code}</p>
        <p className="mt-2 text-xs text-slate-500">
          Name <b>{info.name || '-'}</b> · public host <b>{info.public_host || 'not set'}</b>. When Automatic Onboarding is enabled on Main Server, pairing completes immediately on first start; when manual review is active, your request stays open for 2 days (48 hours).
        </p>
        <div className="mt-4">
          <Button variant="primary" busy={busy} disabled={locked} onClick={request}>
            {info.state === 'waiting' ? 'Refresh Onboarding Request' : 'Request Onboarding'}
          </Button>
        </div>
        {locked && <p className="mt-3 text-xs text-slate-500">{lockNote(info)}</p>}
      </Card>
    </>
  );
}
