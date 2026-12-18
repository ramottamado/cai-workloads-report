# cai-apps scripts (vendored)

A copy of the `scripts/` folder of the `cai-apps` skill, version 0.8.0, from the ramottamado/skills plugin (MIT, see LICENSE), with one local change. Keep the files together: they import each other.

Local change: `cai_package.py` writes `# no runtime dependencies` into an empty `requirements.txt`, because CAI's files API answers 400 "rpc error: ... EOF" to an empty upload (this app has no runtime dependencies). Report it upstream; drop the change once the skill has it.

```bash
uv run --script scripts/cai-apps/cai_apps.py list
uv run --script scripts/cai-apps/cai_apps.py deploy .
```

To update, copy the skill's `scripts/*.py` over these files, change the version above, and keep the local change unless upstream has it. Don't edit them otherwise: black and pyright skip this folder so it stays close to upstream.
