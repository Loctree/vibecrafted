#!/usr/bin/env node
const { spawn } = require("node:child_process");

const child = spawn("vibecrafted", process.argv.slice(2), { stdio: "inherit" });

child.on("error", (error) => {
  if (error.code === "ENOENT") {
    console.error(
      "vibecrafted-npm: Vibecrafted was not found on PATH. Install it from https://vibecrafted.io and open a new terminal.",
    );
    process.exitCode = 127;
  } else {
    console.error(
      `vibecrafted-npm: could not start Vibecrafted (${error.message}).`,
    );
    process.exitCode = 126;
  }
});

child.on("exit", (code, signal) => {
  if (signal) {
    process.kill(process.pid, signal);
  } else {
    process.exitCode = code;
  }
});
