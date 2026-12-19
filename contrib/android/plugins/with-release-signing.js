// Config plugin: sign the production (release) variant with a dedicated
// keystore instead of the template's debug keystore (#1623).
//
// `expo prebuild --clean` regenerates android/, so any signing configuration
// must be re-injected on every prebuild. This plugin patches the generated
// android/app/build.gradle to append a block that reads ../keystore.properties
// (contrib/android/keystore.properties, gitignored) at build time:
//
//   - keystore.properties present and complete -> release variant is signed
//     with the dedicated key; successive production builds update in place.
//   - absent or incomplete -> the block is a no-op and the template's debug
//     signing stays in effect, so dev builds and machines without the key
//     (fresh clones, CI) keep working exactly as before.
//
// One-time setup on a machine (see contrib/android/README.md):
//
//   keytool -genkeypair -v -keystore ~/.android/decafclaw-release.keystore \
//     -alias decafclaw -keyalg RSA -keysize 2048 -validity 10000
//
//   # contrib/android/keystore.properties
//   storeFile=/Users/<you>/.android/decafclaw-release.keystore
//   storePassword=<keystore password>
//   keyAlias=decafclaw
//   keyPassword=<key password>
//
// Never commit the keystore or keystore.properties; back both up off-machine.
// Losing the key forces a one-time uninstall (Android will not update across
// signatures), which drops AsyncStorage settings/tokens.

const fs = require('fs');
const path = require('path');
const { withAppBuildGradle } = require('@expo/config-plugins');

// Marker comment identifying our injected block; also the idempotency key.
const MARKER = 'decafclaw:release-signing';

const REQUIRED_KEYS = ['storeFile', 'storePassword', 'keyAlias', 'keyPassword'];

// Parse Java-style keystore.properties text into a plain object. Returns null
// when any required key is missing or empty, so callers can fall back to the
// template's debug signing instead of failing the build with a confusing
// gradle error.
function parseKeystoreProperties(text) {
  if (typeof text !== 'string') return null;
  const props = {};
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith('#') || trimmed.startsWith('!')) continue;
    const eq = trimmed.indexOf('=');
    if (eq === -1) continue;
    props[trimmed.slice(0, eq).trim()] = trimmed.slice(eq + 1).trim();
  }
  for (const key of REQUIRED_KEYS) {
    if (!props[key]) return null;
  }
  return props;
}

// The gradle block appended to android/app/build.gradle. It resolves the
// keystore at build time (so the same generated project works on machines
// with and without the key) and never inlines credential values.
function releaseSigningGradleBlock() {
  return `
// ${MARKER}
// Appended by plugins/with-release-signing.js. Reads ../keystore.properties
// (relative to android/) at build time; no-op when the file is absent or
// incomplete, leaving the template's debug signing in effect.
def decafclawKeystorePropsFile = rootProject.file('../keystore.properties')
if (decafclawKeystorePropsFile.exists()) {
    def decafclawKeystoreProps = new Properties()
    decafclawKeystorePropsFile.withInputStream { decafclawKeystoreProps.load(it) }
    def decafclawStorePath = decafclawKeystoreProps['storeFile'].toString()
    def decafclawStoreFile
    if (new File(decafclawStorePath).isAbsolute()) {
        decafclawStoreFile = new File(decafclawStorePath)
    } else if (decafclawStorePath.startsWith('~')) {
        decafclawStoreFile = new File(System.getProperty('user.home'), decafclawStorePath.substring(2))
    } else {
        decafclawStoreFile = new File(decafclawKeystorePropsFile.getParentFile(), decafclawStorePath)
    }
    android {
        signingConfigs {
            release {
                storeFile decafclawStoreFile
                storePassword decafclawKeystoreProps['storePassword']
                keyAlias decafclawKeystoreProps['keyAlias']
                keyPassword decafclawKeystoreProps['keyPassword']
            }
        }
        buildTypes {
            release {
                signingConfig signingConfigs.release
            }
        }
    }
}
`;
}

// Pure patch function: append the signing block to generated build.gradle
// contents when (and only when) keystore.properties parses with all required
// keys. Returns the input unchanged when there is nothing to do or when the
// block is already present (idempotent across repeated prebuilds).
function patchAppBuildGradle(contents, keystorePropertiesText) {
  if (typeof contents !== 'string') return contents;
  if (!parseKeystoreProperties(keystorePropertiesText)) return contents;
  if (contents.includes(MARKER)) return contents;
  return contents + '\n' + releaseSigningGradleBlock();
}

function withReleaseSigning(config) {
  return withAppBuildGradle(config, (cfg) => {
    const propsPath = path.join(cfg.modRequest.projectRoot, 'keystore.properties');
    let text = null;
    try {
      text = fs.readFileSync(propsPath, 'utf8');
    } catch (err) {
      if (err.code !== 'ENOENT') throw err;
    }
    if (text !== null && !parseKeystoreProperties(text)) {
      console.warn(
        '[with-release-signing] keystore.properties is missing or incomplete ' +
          `(need ${REQUIRED_KEYS.join(', ')}); falling back to debug signing.`
      );
    }
    const patched = patchAppBuildGradle(cfg.modResults.contents, text);
    if (patched !== cfg.modResults.contents) {
      cfg.modResults = { ...cfg.modResults, contents: patched };
    }
    return cfg;
  });
}

module.exports = withReleaseSigning;
// Exposed for unit tests (plugins/with-release-signing.test.js).
module.exports.MARKER = MARKER;
module.exports.REQUIRED_KEYS = REQUIRED_KEYS;
module.exports.parseKeystoreProperties = parseKeystoreProperties;
module.exports.patchAppBuildGradle = patchAppBuildGradle;
module.exports.releaseSigningGradleBlock = releaseSigningGradleBlock;