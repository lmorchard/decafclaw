import { createRequire } from 'node:module';

import { describe, expect, it } from 'vitest';

const require = createRequire(import.meta.url);
const config = require('./app.config.js');

describe('resolveVersionCode', () => {
  it('uses the ANDROID_VERSION_CODE override when it is a positive integer', () => {
    expect(config.resolveVersionCode({ ANDROID_VERSION_CODE: '424242' })).toBe(424242);
    expect(config.resolveVersionCode({ ANDROID_VERSION_CODE: '1' })).toBe(1);
  });

  it('falls back to wall-clock seconds when no override is set', () => {
    const before = Math.floor(Date.now() / 1000);
    const code = config.resolveVersionCode({});
    const after = Math.floor(Date.now() / 1000);
    expect(code).toBeGreaterThanOrEqual(before);
    expect(code).toBeLessThanOrEqual(after);
  });

  it('falls back when the override is not a positive integer', () => {
    for (const bad of ['', 'abc', '0', '-5', '1.5']) {
      const before = Math.floor(Date.now() / 1000);
      const code = config.resolveVersionCode({ ANDROID_VERSION_CODE: bad });
      const after = Math.floor(Date.now() / 1000);
      expect(code).toBeGreaterThanOrEqual(before);
      expect(code).toBeLessThanOrEqual(after);
    }
  });

  it('never decreases across successive calls, so release updates install in place', () => {
    const first = config.resolveVersionCode({});
    const second = config.resolveVersionCode({});
    expect(second).toBeGreaterThanOrEqual(first);
  });
});

describe('production variant config', () => {
  it('wires an integer versionCode into the android config', () => {
    expect(Number.isInteger(config.android.versionCode)).toBe(true);
    expect(config.android.versionCode).toBeGreaterThan(0);
  });

  it('keeps the production package and display name', () => {
    expect(config.android.package).toBe('com.lmorchard.decafclawvoice');
    expect(config.name).toBe('DecafClaw');
  });
});