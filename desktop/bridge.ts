// window.__superWeb (SuperWebBridge in src/api.ts), backed by the Tauri commands in src-tauri/.
// The service token goes to Rust once and is never readable from the page.
import { invoke } from '@tauri-apps/api/core';
import { listen } from '@tauri-apps/api/event';
import '../src/api'; // for the Window.__superWeb type

window.__superWeb = {
  isNativeiOS: false,
  request: (method, path, body) => invoke('api_request', { method, path, body }),
  openExternal: (url) => invoke('open_external', { url }),
  onEvent: (name, cb) => {
    // Rust relays the service's server-sent events under their own names.
    const off = listen(name, (event) => cb(event.payload));
    return () => void off.then((unlisten) => unlisten());
  },
  setToken: (token) => invoke('set_token', { token }),
  webLogin: () => invoke('spotify_web_login'),
  signIn: (url, redirectPrefix) => invoke('spotify_sign_in', { url, redirectPrefix }),
};
