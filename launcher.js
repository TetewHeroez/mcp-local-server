const { spawn } = require("child_process");

const [command, ...args] = process.argv.slice(2);

const child = spawn(command, args, {
  cwd: __dirname,
  windowsHide: true,
  shell: false,
  stdio: ["ignore", "pipe", "pipe"],
  env: { ...process.env, PYTHONUNBUFFERED: "1" },
});

child.stdout.pipe(process.stdout);
child.stderr.pipe(process.stderr);

child.on("error", (err) => {
  console.error(err.message);
  process.exit(1);
});

child.on("exit", (code) => {
  process.exit(code ?? 0);
});

const shutdown = () => {
  if (!child.killed) {
    child.kill();
  }
  process.exit(0);
};

process.on("SIGINT", shutdown);
process.on("SIGTERM", shutdown);
