import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Crosshair, KeyRound } from 'lucide-react';
import toast from 'react-hot-toast';
import { api, errMsg } from '../api';
import { useSession } from '../App';
import { Button, Field, Input } from '../components/ui';

export default function Setup() {
  const { refresh } = useSession();
  const navigate = useNavigate();
  const [step, setStep] = useState(0);
  const [form, setForm] = useState({ code: '', username: '', password: '', confirm: '' });
  const [busy, setBusy] = useState(false);

  const verify = async (e) => {
    e.preventDefault();
    setBusy(true);
    try {
      await api.post('/setup/verify', { code: form.code });
      setStep(1);
    } catch (err) {
      toast.error(errMsg(err));
    } finally {
      setBusy(false);
    }
  };

  const create = async (e) => {
    e.preventDefault();
    if (form.password !== form.confirm) {
      toast.error('The passwords do not match');
      return;
    }
    setBusy(true);
    try {
      await api.post('/setup/owner', form);
      await refresh();
      navigate('/');
    } catch (err) {
      toast.error(errMsg(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex min-h-full items-center justify-center p-6">
      <form onSubmit={step === 0 ? verify : create} className="w-full max-w-sm space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-6">
        <div className="flex items-center gap-2">
          <Crosshair className="text-emerald-400" />
          <div>
            <div className="font-bold tracking-wide text-emerald-400">BLR NODE</div>
            <div className="text-xs text-slate-500">First-run setup</div>
          </div>
        </div>
        {step === 0 ? (
          <Field label="Setup code" hint="Printed in the node log when it starts, until an owner exists.">
            <Input autoFocus value={form.code} onChange={(e) => setForm({ ...form, code: e.target.value })} />
          </Field>
        ) : (
          <>
            <p className="text-sm text-slate-400">Create the owner for this node. This is not a game account.</p>
            <Field label="Username">
              <Input autoFocus value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} />
            </Field>
            <Field label="Password" hint="At least 8 characters.">
              <Input type="password" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} />
            </Field>
            <Field label="Confirm password">
              <Input type="password" value={form.confirm} onChange={(e) => setForm({ ...form, confirm: e.target.value })} />
            </Field>
          </>
        )}
        <Button type="submit" variant="primary" icon={KeyRound} busy={busy} className="w-full">
          {step === 0 ? 'Continue' : 'Create owner'}
        </Button>
      </form>
    </div>
  );
}
