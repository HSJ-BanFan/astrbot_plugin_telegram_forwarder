const deny = () => { throw new Error('offline guard blocked Node network or subprocess'); };
const net = require('node:net');
net.connect = net.createConnection = net.Socket.prototype.connect = deny;
require('node:dgram').Socket.prototype.send = deny;
for (const name of ['node:http', 'node:https', 'node:http2', 'node:tls']) {
  const mod = require(name);
  for (const key of ['request', 'get', 'connect', 'createConnection']) if (key in mod) mod[key] = deny;
}
const dns = require('node:dns');
for (const mod of [dns, dns.promises, dns.Resolver.prototype, dns.promises.Resolver.prototype]) {
  for (const key of Object.getOwnPropertyNames(mod)) {
    if (key.startsWith('resolve') || ['lookup', 'lookupService', 'reverse'].includes(key)) mod[key] = deny;
  }
}
globalThis.fetch = globalThis.WebSocket = deny;
const cp = require('node:child_process');
const spawn = cp.spawn;
cp.spawn = (command, args, options) => {
  const match = args && args.some(arg => /tests[/\\]frontend[/\\]merge_rules\.mjs$/.test(arg));
  const inherited = !options?.env || options.env.NODE_OPTIONS === process.env.NODE_OPTIONS;
  if (command !== process.execPath || !match || !inherited || options?.shell) return deny();
  return spawn(command, args, options);
};
for (const key of ['exec', 'execSync', 'execFile', 'execFileSync', 'spawnSync', 'fork']) cp[key] = deny;
require('node:module').syncBuiltinESMExports();
