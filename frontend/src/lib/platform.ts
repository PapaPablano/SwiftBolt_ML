/**
 * Desktop runtime detection helpers for the Tauri v2 Windows client.
 */

export function isTauriDesktop(): boolean {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window;
}
