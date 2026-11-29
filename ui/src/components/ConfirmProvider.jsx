import { createContext, useCallback, useContext, useRef, useState } from 'react';
import { Button, Modal } from './ui';

const ConfirmContext = createContext(null);

/** Promise-based in-app confirmation: `if (!(await confirm({...}))) return;` */
export function ConfirmProvider({ children }) {
  const [opts, setOpts] = useState(null);
  const resolver = useRef(null);

  const confirm = useCallback((o) => new Promise((resolve) => {
    resolver.current = resolve;
    setOpts(o);
  }), []);

  const close = (value) => {
    resolver.current?.(value);
    resolver.current = null;
    setOpts(null);
  };

  return (
    <ConfirmContext.Provider value={confirm}>
      {children}
      <Modal
        open={!!opts}
        title={opts?.title}
        onClose={() => close(false)}
        footer={
          <>
            <Button onClick={() => close(false)}>{opts?.cancelLabel || 'Cancel'}</Button>
            <Button variant={opts?.destructive ? 'danger' : 'primary'} onClick={() => close(true)}>
              {opts?.confirmLabel || 'Confirm'}
            </Button>
          </>
        }
      >
        <div className="space-y-2 text-sm text-slate-300">{opts?.message}</div>
      </Modal>
    </ConfirmContext.Provider>
  );
}

export const useConfirm = () => useContext(ConfirmContext);
