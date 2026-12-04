"use strict";

const fs = require("node:fs");
const Module = require("node:module");

const baseUrl = process.env.PAPERLESS_BASE_URL;
const apiToken = process.env.PAPERLESS_API_TOKEN;

if (!baseUrl || !apiToken) {
  throw new Error("PAPERLESS_BASE_URL and PAPERLESS_API_TOKEN must be set");
}

// Preserve the package's existing CLI contract without putting either
// positional value in the kernel-managed process command line. runMain loads
// the npm executable as the main module after process.argv is replaced in JS.
const cliPath = fs.realpathSync("/usr/local/bin/paperless-mcp");
const forwardedArgs = process.argv.slice(2);
process.argv = [process.execPath, cliPath, baseUrl, apiToken, ...forwardedArgs];
delete process.env.PAPERLESS_API_TOKEN;
Module.runMain();
