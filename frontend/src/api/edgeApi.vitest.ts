import { afterEach, describe, expect, it, vi } from 'vitest';
import { isTauriDesktop } from '../lib/platform';

describe('Windows Desktop Platform & Edge API', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('detects non-Tauri browser runtime cleanly', () => {
    expect(isTauriDesktop()).toBe(false);
  });

  it('supports import.meta.env natively under Vitest', () => {
    expect(import.meta.env).toBeDefined();
  });
});
