// Runs n8n/sendtrack/dryrun/smtp_sink.js unchanged as the site's SMTP sink container (deploy/compose/base.yml,
// profile `sink`). The sink listens on 127.0.0.1 because dryrun.py runs it inside the n8n container; here it
// is its own container, reached by dry tenants' n8n as smtp-sink:2525 over their network, so the one thing
// this wrapper changes is the listen address. It captures and never delivers -- that code is not touched.
//
//   node run_sink.js <outdir> [port]
'use strict';
const net = require('net');

const listen = net.Server.prototype.listen;
net.Server.prototype.listen = function (port, host, ...rest) {
  if (host === '127.0.0.1') host = '0.0.0.0';
  return listen.call(this, port, host, ...rest);
};
process.argv = [process.argv[0], '/opt/sink/smtp_sink.js'].concat(process.argv.slice(2));
require('/opt/sink/smtp_sink.js');
