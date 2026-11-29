import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Crosshair, LogIn } from 'lucide-react';
import toast from 'react-hot-toast';
import { api, errMsg } from '../api';
import { useSession } from '../App';
import { Button, Field, Input } from '../components/ui';

export default function Login() {
  const { refresh } = useSession();
  const navigate = useNavigate();
  const [form, setForm] = useState({ username: '', password: '' });
  const [busy, setBusy] = useState(false);

  const submit = async (e) => {
    e.preventDefault();
    setBusy(true);
    try {
      await api.post('/auth/login', form, { allow401: true });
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
      <form onSubmit={submit} className="w-full max-w-sm space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-6">
        <div className="flex items-center gap-2">
          <Crosshair className="text-emerald-400" />
          <div>
            <div className="font-bold tracking-wide text-emerald-400">BLR NODE</div>
            <div className="text-xs text-slate-500">This machine's game servers · sign in</div>
          </div>
        </div>
        <Field label="Username">
          <Input autoFocus autoComplete="username" value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} />
        </Field>
        <Field label="Password" hint="At least 8 characters.">
          <Input type="password" autoComplete="current-password" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} />
        </Field>
        <Button type="submit" variant="primary" icon={LogIn} busy={busy} className="w-full">Sign in</Button>
      </form>
    </div>
  );
}
