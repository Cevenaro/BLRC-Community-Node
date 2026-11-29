import React from 'react';
import ReactDOM from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { Toaster } from 'react-hot-toast';
import App from './App';
import { ConfirmProvider } from './components/ConfirmProvider';
import './index.css';

ReactDOM.createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <BrowserRouter>
      <ConfirmProvider>
        <App />
      </ConfirmProvider>
      <Toaster
        position="top-right"
        toastOptions={{ style: { background: '#1e293b', color: '#e2e8f0', border: '1px solid #334155', fontSize: 14 } }}
      />
    </BrowserRouter>
  </React.StrictMode>,
);
