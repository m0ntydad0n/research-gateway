# Optional Hermes web provider

This bridge is optional. Ordinary CLI and MCP use require no Hermes changes. Check your Hermes version's plugin documentation before enabling a backend; plugin contracts can change.

Install Research Gateway in its own environment. In that environment, locate the pure-stdlib provider:

```sh
python -c "import rgw.server.hermes_provider as p; print(p.__file__)"
```

Set `RGW_HERMES_PROVIDER` to that absolute path and `RGW_BIN` to the environment's absolute `rgw` executable path in the environment that launches Hermes. Copy the `web-rgw` directory into the intended Hermes profile's user plugin directory. Enable it using Hermes's documented plugin controls, then select `rgw` as the search and extract backend. Do not copy a credential store or change unrelated profiles.

The provider launches the standalone CLI instead of importing its extraction dependencies into Hermes. Search is capable of metered calls when explicitly enabled through `RGW_HERMES_ALLOW_PAID`; direct extraction remains unmetered. The default estimated run cap is $0.40 unless `RGW_RUN_CAP_USD` overrides it; `RGW_HERMES_RUN_CAP_USD` changes the bridge default. Pass `RGW_RUN_ID` through worker launch environments to share a run budget. This integration does not alter your launcher.

Rollback: restore the previous web backend in that profile and disable this plugin. No daemon or global dependency installation is required.
