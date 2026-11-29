import { createContext, useCallback, useContext, useEffect, useState } from 'react';
import { Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { api } from './api';
import Layout from './components/Layout';
import { Spinner } from './components/ui';
import Login from './pages/Login';
import Setup from './pages/Setup';
import Dashboard from './pages/Dashboard';
import Servers from './pages/Servers';
import Onboarding from './pages/Onboarding';
import Settings from './pages/Settings';
import Dlc from './pages/Dlc';

const SessionContext = createContext(null);
export const useSession = () => useContext(SessionContext);

export function useCan() {
  const { user } = useSession();
  return () => !!user;
}

export default function App() {
  const [status, setStatus] = useState(null);
  const navigate = useNavigate();
  const location = useLocation();

  const refresh = useCallback(async () => {
    try {
      setStatus(await api.get('/auth/status', { allow401: true }));
    } catch {
      setStatus({ setup_complete: true, user: null, error: true });
    }
  }, []);

  useEffect(() => { refresh(); }, [refresh]);

  useEffect(() => {
    const onUnauth = () => { refresh(); navigate('/login'); };
    const onSetup = () => { refresh(); navigate('/setup'); };
    window.addEventListener('panel:unauthorized', onUnauth);
    window.addEventListener('panel:setup-required', onSetup);
    return () => {
      window.removeEventListener('panel:unauthorized', onUnauth);
      window.removeEventListener('panel:setup-required', onSetup);
    };
  }, [navigate, refresh]);

  if (!status) return <div className="p-8"><Spinner /></div>;

  const inSetup = !status.setup_complete;
  const path = location.pathname;
  if (inSetup && path !== '/setup') return <Navigate to="/setup" replace />;
  if (!inSetup && !status.user && path !== '/login') return <Navigate to="/login" replace />;

  return (
    <SessionContext.Provider value={{ ...status, refresh }}>
      <Routes>
        <Route path="/setup" element={inSetup ? <Setup /> : <Navigate to="/" replace />} />
        <Route path="/login" element={status.user ? <Navigate to="/" replace /> : <Login />} />
        <Route element={<Layout />}>
          <Route index element={<Dashboard />} />
          <Route path="servers" element={<Servers />} />
          <Route path="dlc" element={<Dlc />} />
          <Route path="onboarding" element={<Onboarding />} />
          <Route path="settings" element={<Settings />} />
        </Route>
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </SessionContext.Provider>
  );
}
