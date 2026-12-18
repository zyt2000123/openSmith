import { verifyDaemon } from "./dev-server.js";

// A login service has no interactive shell to verify the provisional worker.
// Its controller accepts only this one-line receipt on stdout.
try {
  const nonce = process.argv[2] ?? "";
  await verifyDaemon(nonce, true);
  process.stdout.write(`SMITH_VERIFIED ${nonce}\n`);
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
}
