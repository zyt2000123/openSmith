#!/usr/bin/env node
// Capture the directory from which the global CLI was invoked before any
// runtime/bootstrap code can change the process working directory.
process.env.SMITH_PROJECT_CWD ??= process.cwd();

if (process.argv[2] === "doctor") {
  const { runDoctorCli } = await import("../dist/doctor.js");
  const exitCode = await runDoctorCli(process.argv.slice(3));
  process.exit(exitCode);
}

if (process.argv[2] === "endpoint") {
  const { runEndpointCli } = await import("../dist/endpoint.js");
  process.exit(runEndpointCli(process.argv.slice(3)));
}

if (process.argv[2] === "daemon") {
  const { runDaemonCli } = await import("../dist/daemon.js");
  const result = await runDaemonCli(process.argv.slice(3));
  if (result !== "attach") process.exit(result);
}

await import("../dist/index.js");
