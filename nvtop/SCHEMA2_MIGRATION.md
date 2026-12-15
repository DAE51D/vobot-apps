# nvtop app: nvstats-service schema 2 migration guide

> **Status (2026-12-15):** nvstats-service **2.0.0 (schema 2) is implemented and deployed** on all
> hosts (EVO-X2, Proxmox, LXC 106; commit `e3b33e9` on branch `unified-task-cards`, not yet
> tagged/merged while the owner live-tests). The three desktop clients (onvtop, knvtop, turzx) already
> speak schema 2. **This app is the only remaining schema-1 consumer and its Processes page is
> broken against a 2.0.0 daemon until updated** (it reads the removed `gpu_procs`). This file is the
> exact change list, verified against a live minimal-view sample from EVO-X2 on 2026-12-15.
> Design spec and plan: `Code/docs/superpowers/specs/2026-12-14-nvstats-unified-task-cards-design.md`
> and `.../plans/2026-12-14-nvstats-unified-task-cards.md`.

## What changes on the wire

Schema 2 replaces **two** top-level keys with **one**:

- `gpu_procs[]` — **removed**
- `llm { llama: [...], ollama: [...], ... }` — **removed** (this app never read it)
- `tasks[]` — **new**, one nested card per GPU-visible task (LLM engine or plain GPU process)
- `ollama_models[]` — moves from `llm.ollama_models` to top level (this app never read it)
- `schema` — bumps `1` → `2`

Everything else this app reads is **unchanged**: `gpu`, `npu`, `sys.cpu`, and all meta keys
(`version`, `git_commit`, ...). Gauges, History and Details pages need no changes.

## The new card shape (what survives in the minimal view)

The minimal view (`GET /api/v1/sample` without `full=1`) — the only view this app uses — trims
each card to exactly these keys:

```json
{
  "pid": 3111,
  "process": { "name": "llama-server", "user": "dae51d", "cpu_pct": 12.0 },
  "gpu": { "pct": 42.1, "vram_kb": 1048576, "types": ["compute"] },
  "task": { "category": "llm", "title": "llama.cpp [qwen4-35b]" },
  "style": { "color": "#4d9fff" }
}
```

Notes that matter for this app:

- **No `argv` and no `cmdline` in the minimal view** (schema 1 never had them either — the old
  `_minimal_proc` truncated `cmdline` to 1024 chars; schema 2 drops it entirely). The Processes
  page's "every CLI flag on its own line" feature has **no data source** in schema 2's minimal
  view. Two options, owner's call at update time:
  1. **Keep the minimal call** and drop the flag lines (simplest; RAM-friendly; the daemon's
     `task.title` replaces the argv0 line as the process label).
  2. **Fetch `?full=1`** for the Processes page only, which carries `process.argv` — but the full
     view is much larger and defeats the minimal view's RAM sizing. Not recommended for the dock.
- **Redaction is now done by the daemon** at build time (keyword list: `user, password, token,
  jwt, key, api, secret, credential, auth, passw` → `***`). If you ever do fetch the full view,
  secret-looking flag values arrive pre-masked; the app needs no redaction logic of its own.
- `gpu.types` replaces the old flat `type` field: NPU detection becomes
  `'npu' in (gpu.get('types') or [])`. `types` can hold several values
  (live: `["graphic", "compute"]`; flm cards carry `"npu"` even when the GPU scan reports the pid
  under another type, as of `e3b33e9`).
- `task.category` is `"llm"` or `"gpu"` — if you ever want to show or hide LLM tasks, filter on
  it client-side. **Ordering in the minimal view is NOT llm-first** (that is only the full view): the minimal
  view returns at most **5** tasks (`MINIMAL_PROCS = 5` in the daemon), ranked by VRAM desc across
  both categories, with up to 2 slots reserved for NPU tasks, which are **appended at the end**
  (their `vram_kb` is often `null`). Live example order: llm 30 GB, gpu 216 MB, gpu 190 MB,
  gpu 136 MB, llm(NPU, null vram). The daemon already did the trimming, so the app can drop its
  own top-4 / NPU-slot logic and just render the list (budget for 5 rows, or slice to 4 and
  accept losing the last).
- `style.color` is a hex string or `null` (plain GPU task). Optional garnish for the dock; ignore
  if not wanted.
- `task.title` is the daemon-resolved display string (labels baked in, e.g. `llama.cpp [m.gguf]`,
  `Lemonade [lemond]`). Use it as the per-process label instead of composing `argv0`. **If the
  task has an alias the title is just the alias** (e.g. live: `qwen4-35b-a3b-q4kxl-evox2`, no
  `llama.cpp [...]` wrapper), and a plain GPU task's title is its process name. Titles are also
  redacted by the daemon (a keyword in the model/alias masks it in the title too).

## Exact code changes in `apps/nvtop/__init__.py`

### 1. Sample normalization (~line 346)

Current schema-1 loop:

```python
for p in data.get('gpu_procs') or []:
    ...
    'command': str(p.get('cmdline') or name),
    'is_npu': 'npu' in (p.get('type') or []),
```

Schema-2 equivalent:

```python
for p in data.get('tasks') or []:
    if not isinstance(p, dict):
        continue
    proc = p.get('process') or {}
    gpu = p.get('gpu') or {}
    task = p.get('task') or {}
    name = str(proc.get('name') or '?')
    norm.append({
        'pid': str(p.get('pid') or '?'),
        'name': name,
        'gpu_mem_mib': float(gpu.get('vram_kb') or 0) / 1024.0,
        'cpu_percent': proc.get('cpu_pct'),
        'title': str(task.get('title') or name),
        'is_npu': 'npu' in (gpu.get('types') or []),
    })
```

(`command`/flag lines dropped per the decision above — or kept if you switch that page to
`?full=1` and read `process.argv`.)

The existing top-4 sort + 1 reserved NPU slot logic (lines ~359-363) still works on the new
fields, but is now redundant: the daemon sends at most 5 already-ranked tasks with NPU slots
reserved. Note `vram_kb` can be `null` (NPU tasks), so keep the `or 0` guard.

### 2. Process block renderer (`_format_process_block`, ~line 855)

- Label line: use `p['title']` (daemon-resolved) instead of tokenizing `cmd` for argv0.
- Summary line: unchanged (`GPU/NPU: <mib> MiB / CPU: <x>% / PID: <pid>`).
- Flag lines: gone in the minimal view (see decision above). If kept via `?full=1`, note the
  daemon pre-redacts and `task.flags` (full view only) already carries parsed `--flag value`
  pairs — simpler than re-tokenizing `argv` client-side.

### 3. Schema gate (cheap insurance, same as the other clients)

At the top of the fetch handler:

```python
if data.get('schema') != 2:
    # show a one-line "update nvstats-service" notice on the Details page
    # instead of silently rendering an empty process list
```

A schema-1 daemon (like every host runs today) will fail this check once the app is updated —
that's intentional: it tells you which side is stale instead of showing an empty Processes page.

## Suggested app version bump

Next release: **1.4.0** (schema-2 support, Processes page rework). Stamp `GIT_COMMIT` at deploy
time as usual; the Details page will then show both commits, which is how you'll confirm the app
and daemon agree on schema.

## What does NOT change

- Endpoint, auth, poll cadence, timeout handling — untouched.
- Gauges / History / Details rendering — untouched (`gpu`, `npu`, `sys.cpu`, meta keys identical).
- Offline view, scroll mode, encoder handling — untouched.
- The app never read `llm`, so the removal of the LLM buckets costs it nothing.

## Verifying against the live daemon (added 2026-12-15)

```
curl -s http://evo-x2.home.lan:8039/api/v1/sample | python3 -m json.tool | head -60
```

Top-level keys of the minimal sample: `schema, host, seq, ts, version, git_commit, gpu, npu, sys, tasks`
(`sys` carries only `cpu`). Payload is about 2 KB with 5 tasks. Check `schema == 2` and
`git_commit` (currently `e3b33e9`; the Details page shows both the app's and the daemon's commit).
Redaction is complete in this view: no `argv`, `cmdline`, `flags` or identity fields are sent.

## Windows-session checklist

1. `git pull` this repo on the Windows PC.
2. Apply sections 1-3 above to `apps/nvtop/__init__.py`; bump to 1.4.0.
3. Point the dock at a 2.0.0 daemon (all three hosts are on it) and confirm the Processes page shows
   the daemon `title` per row and the schema-gate notice appears if you point it at an old daemon.
4. Open question for the owner: keep the minimal call (no flag lines), or accept the larger payload
   of `?full=1` for the Processes page only. Minimal is recommended for RAM.
