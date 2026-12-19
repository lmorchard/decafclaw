import { createRequire } from 'node:module';

import { describe, expect, it } from 'vitest';

const require = createRequire(import.meta.url);
const signing = require('./with-release-signing.js');

const VALID_PROPERTIES = [
  'storeFile=/Users/les/.android/decafclaw-release.keystore',
  'storePassword=hunter2',
  'keyAlias=decafclaw',
  'keyPassword=hunter3',
].join('\n');

// Stand-in for the generated android/app/build.gradle signing section.
const TEMPLATE_GRADLE = [
  'android {',
  '    signingConfigs {',
  '        debug {',
  "            storeFile file('debug.keystore')",
  "            storePassword 'android'",
  "            keyAlias 'androiddebugkey'",
  "            keyPassword 'android'",
  '        }',
  '    }',
  '    buildTypes {',
  '        release {',
  '            signingConfig signingConfigs.debug',
  '        }',
  '    }',
  '}',
  '',
].join('\n');

describe('parseKeystoreProperties', () => {
  it('parses key=value pairs, ignoring comments and blank lines', () => {
    const parsed = signing.parseKeystoreProperties(
      ['# a comment', '', ...VALID_PROPERTIES.split('\n'), '! another comment'].join('\n')
    );
    expect(parsed).toEqual({
      storeFile: '/Users/les/.android/decafclaw-release.keystore',
      storePassword: 'hunter2',
      keyAlias: 'decafclaw',
      keyPassword: 'hunter3',
    });
  });

  it('trims whitespace around keys and values', () => {
    const parsed = signing.parseKeystoreProperties('  storePassword =  hunter2  \nkeyAlias=decafclaw');
    expect(parsed).toBeNull(); // incomplete: still missing required keys
    const complete = signing.parseKeystoreProperties(
      `storeFile=/k.jks\nstorePassword=hunter2\nkeyAlias=decafclaw\n  keyPassword =hunter3 `
    );
    expect(complete).toEqual({
      storeFile: '/k.jks',
      storePassword: 'hunter2',
      keyAlias: 'decafclaw',
      keyPassword: 'hunter3',
    });
  });

  it('returns null when a required key is missing', () => {
    expect(signing.parseKeystoreProperties('storeFile=/k.jks\nstorePassword=p\n')).toBeNull();
  });

  it('returns null when a required value is empty', () => {
    expect(
      signing.parseKeystoreProperties(
        'storeFile=/k.jks\nstorePassword=\nkeyAlias=decafclaw\nkeyPassword=p\n'
      )
    ).toBeNull();
  });

  it('returns null for non-string input', () => {
    expect(signing.parseKeystoreProperties(null)).toBeNull();
    expect(signing.parseKeystoreProperties(undefined)).toBeNull();
  });
});

describe('releaseSigningGradleBlock', () => {
  it('reads ../keystore.properties at build time instead of inlining secrets', () => {
    const block = signing.releaseSigningGradleBlock();
    expect(block).toContain(signing.MARKER);
    expect(block).toContain("rootProject.file('../keystore.properties')");
    expect(block).toContain('signingConfigs.release');
    expect(block).toContain('signingConfig signingConfigs.release');
    // The block must not bake credential values into the generated gradle file.
    expect(block).not.toContain('hunter2');
  });

  it('expands ~ and resolves relative storeFile paths', () => {
    const block = signing.releaseSigningGradleBlock();
    expect(block).toContain("System.getProperty('user.home')");
    expect(block).toContain('getParentFile()');
  });
});

describe('patchAppBuildGradle', () => {
  it('leaves the template untouched when keystore.properties is absent or incomplete', () => {
    expect(signing.patchAppBuildGradle(TEMPLATE_GRADLE, null)).toBe(TEMPLATE_GRADLE);
    expect(signing.patchAppBuildGradle(TEMPLATE_GRADLE, undefined)).toBe(TEMPLATE_GRADLE);
    expect(signing.patchAppBuildGradle(TEMPLATE_GRADLE, 'storeFile=/k.jks\n')).toBe(TEMPLATE_GRADLE);
  });

  it('appends the release signing block when properties are valid', () => {
    const patched = signing.patchAppBuildGradle(TEMPLATE_GRADLE, VALID_PROPERTIES);
    expect(patched.startsWith(TEMPLATE_GRADLE)).toBe(true);
    expect(patched).toContain(signing.MARKER);
    expect(patched).toContain('signingConfig signingConfigs.release');
  });

  it('is idempotent: patching an already-patched file does not duplicate the block', () => {
    const once = signing.patchAppBuildGradle(TEMPLATE_GRADLE, VALID_PROPERTIES);
    expect(signing.patchAppBuildGradle(once, VALID_PROPERTIES)).toBe(once);
  });

  it('passes non-string contents through unchanged', () => {
    expect(signing.patchAppBuildGradle(null, VALID_PROPERTIES)).toBeNull();
  });
});