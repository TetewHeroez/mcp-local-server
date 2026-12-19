module.exports = {
  apps: [
    {
      name: "mcp-server",
      script: "launcher.js",
      args: [
        "C:\\Users\\USERNAME\\Documents\\mcp-local-server\\.venv\\Scripts\\python.exe",
        "server.py",
      ],
      cwd: "C:\\Users\\USERNAME\\Documents\\mcp-local-server",
      autorestart: true,
      max_restarts: 5,
      min_uptime: "5s",
      watch: false,
      windowsHide: true,
    },
    {
      name: "mcp-tunnel",
      script: "launcher.js",
      args: [
        "cloudflared.exe",
        "tunnel",
        "--edge-ip-version",
        "4",
        "--protocol",
        "http2",
        "run",
        "YOUR-TUNNEL-NAME",
      ],
      cwd: "C:\\Users\\USERNAME\\Documents\\mcp-local-server",
      autorestart: true,
      max_restarts: 5,
      min_uptime: "5s",
      watch: false,
      windowsHide: true,
    },
  ],
};
