/// <reference types="vite/client" />
export const serverUrl = import.meta.env.VITE_API_SAME_ORIGIN === 'true'
  ? window.location.origin
  : `http://${window.location.hostname}:${import.meta.env.VITE_API_PORT || '8000'}`

const stateSocket = new URL('/ws/state', serverUrl)
stateSocket.protocol = stateSocket.protocol === 'https:' ? 'wss:' : 'ws:'
export const stateSocketUrl = stateSocket.href
