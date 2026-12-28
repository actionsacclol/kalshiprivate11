import React from 'react';
import ReactDOM from 'react-dom/client';
import { loadLanguage } from './i18n';
import './index.css';

// The pages come after the language: their labels are read as they load.
void loadLanguage()
  .then(() => import('./App'))
  .then(({ default: App }) => {
    ReactDOM.createRoot(document.getElementById('root')!).render(
      <React.StrictMode>
        <App />
      </React.StrictMode>,
    );
  });
