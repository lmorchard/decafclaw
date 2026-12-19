const base = require('./app.json').expo;

const variant = process.env.APP_VARIANT ?? 'production';
const isDev = variant === 'development';

// versionCode policy (#1623): Android installs a production build over a
// previous one only when its versionCode is not lower, so every release needs
// an increasing integer. ANDROID_VERSION_CODE wins when set to a positive
// integer (reproducible builds); otherwise wall-clock seconds, which increase
// with every release on a given machine and never decrease.
function resolveVersionCode(env = process.env) {
  const fromEnv = Number(env.ANDROID_VERSION_CODE);
  if (Number.isInteger(fromEnv) && fromEnv > 0) return fromEnv;
  return Math.floor(Date.now() / 1000);
}

const android = {
  ...base.android,
  package: isDev ? 'com.lmorchard.decafclawvoice.dev' : 'com.lmorchard.decafclawvoice',
  versionCode: resolveVersionCode(),
};

module.exports = {
  ...base,
  name: isDev ? 'DecafClaw Dev' : 'DecafClaw',
  android,
  // Exposed for unit tests (app.config.test.js); Expo ignores it.
  resolveVersionCode,
};
