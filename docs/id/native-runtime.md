# Native agent runtime

Native runtime menggantikan CLI bridge untuk task `explore`: dispatcher
berbicara langsung dengan API model dan model memakai tools di dalam
container. CLI bridge tetap default.

## Konfigurasi

```yaml
tasks:
  explore:
    timeout: 600
    conclude_timeout: 120
    native: true          # aktifkan agent loop

providers:
  - name: local-vllm
    type: openai_compat
    base_url: http://vllm.internal:8000/v1
    # api_key: ...        # opsional

models:
  - name: fast
    provider: local-vllm
    model: Qwen/Qwen3-32B          # id model native provider
    max_tokens: 4096
    temperature: 0.4
    input_cost_per_mtok: 0.0       # USD per juta token; self-hosted = 0
    output_cost_per_mtok: 0.0

routing:
  explore: [fast]        # chain; model pertama yang healthy menang
```

Tanpa `native: true` (atau tanpa providers/models/routing) perilaku
lama tidak berubah — registry provider dibangun lazily dan bridge
dipakai.

## Alur

1. Scheduler memilih worker, klaim intent, lalu `run_native_explore_task`.
2. `ProviderRegistry.resolve("explore")` memilih model dari routing chain.
3. Healthcheck container tetap dijalankan (tercatat sebagai run).
4. `AgentLoop` berjalan: model memanggil tools (`run_command`,
   `read_file`, `write_file`, `http_request`, `submit_result`) yang
   dieksekusi di container proyek.
5. Steering hint dari `POST /projects/{id}/hint-queue` disuntik antar
   langkah (konsumsi atomik, tidak pernah dua kali).
6. Event (`task.started`, `tool.started`, `tool.output`,
   `steering.received`, `task.finished`, `error`) di-buffer
   `EventPublisher` dan dikirim batch ke `POST /projects/{id}/events`;
   UI berlangganan `/events/stream` (SSE).
7. Satu baris `task_runs` merangkum loop dengan `tokens_in`,
   `tokens_out`, `cost_usd`; conclude mengutip `run_id` tersebut
   sehingga rantai evidence tetap utuh.

## Budget

`AgentBudget` (default): 30 langkah, 200k token, $5, 30 menit wall
clock. `tasks.explore.timeout` menjadi `max_wall_seconds`. Jawaban prosa
(panggilan `submit_result` tidak dilakukan) mendapat satu nudge, lalu
loop berakhir.

## Operasi (v0.3.3-ops)

- **Scope**: proyek punya `scope` (domains, cidrs, exclusions). Tool
  call di luar scope ditolak kembali ke model, bukan dieksekusi.
  `PUT /projects/{id}/scope`.
- **Risk & approval**: intent dengan `risk_class` high/critical
  menunggu `POST /intents/{id}/approve` sebelum dispatcher menjalankannya;
  `/reject` mencatat penolakan untuk audit.
- **Budget**: `budget` proyek (max_usd, max_tokens, max_tool_calls,
  deadline) menghentikan dispatch baru saat tercapai; task berjalan
  tetap selesai.
- **Resource locks**: `POST /projects/{id}/locks/acquire` — kepemilikan
  eksklusif target berisiko dengan TTL; lock kadaluarsa direklaim otomatis.
- **Secrets**: kredensial tersimpan terenkripsi (FREX_SECRET_KEY);
  fakta mengutip `secret://name`. Nilai hanya lewat
  `GET /secrets/{name}?reveal=1` dengan auth aktif.
- **Ingest**: `frex ingest --type nmap|nuclei --file <output>` mengisi
  graf dari output tool tanpa LLM (fakta lahir terverifikasi).

## Endpoint terkait

- `POST /projects/{id}/hint-queue` — enqueue steering (ephemeral).
- `GET  /projects/{id}/hint-queue` — konsumsi hint pending.
- `POST /projects/{id}/events` — batch event dari dispatcher.
- `GET  /projects/{id}/events?since=N` — polling dengan cursor.
- `GET  /projects/{id}/events/stream` — SSE dengan heartbeat.
- `GET  /projects/{id}/usage` — rollup token & biaya per task type.

## Batasan MVP

- Interactive sessions (reverse shell, SSH) belum didukung tool.
- `submit_result` wajib: loop tidak menerima jawaban akhir berupa prosa.
- Scope checking pluggable; kebijakan operasi nyata didefinisikan di
  Fase 4.
- Container E2E lulus lokal pada 2026-11-27; CI masih opt-in
  (`FREX_E2E=1`) karena image worker berukuran 15 GB.

## Pengerasan (v0.5)

Empat lapisan diletakkan antara model dan target. Tidak satu pun
bergantung pada output model — semuanya kode.

- **Permission gate** (`runtime/permissions.py`) — terpisah dari scope
  guard. Tier: 0 otomatis, 1 otomatis+log, 2 approval per sesi, 3
  approval per aksi (tanpa cache). Tool tak dikenal default tier 3
  (fail-closed); tool tier 2/3 tanpa kanal approval = DENY. Konfigurasi
  (`tool_risk_tiers`) hanya bisa menaikkan tier, tidak menurunkan tier
  3. Setiap keputusan dicatat sebagai fact `kind=action_log`.
- **Skills** (`runtime/skills.py`) — playbook markdown + YAML. Setiap
  langkah lewat executor dan gate yang SAMA dengan panggilan manual;
  DENY menghentikan playbook. Stop condition dievaluasi di kode, bukan
  oleh model.
- **Browser session** (`runtime/browser.py`) — aksi Playwright stateful:
  `open_session`, `navigate`, `extract`, `screenshot`, `click`, `fill`,
  `close_session`. Scope guard memeriksa ULANG setiap URL, jadi sesi
  tidak bisa keluar scope di tengah alur. `click`/`fill` tier 2. Backend
  opsional (`uv sync --extra browser`) dan memakai Chromium yang sudah
  ada (`FREX_CHROMIUM_EXECUTABLE`).
- **Engagement budget** (`runtime/engagement.py`) — ledger bersama:
  `max_total_tool_calls`, `max_wall_clock_minutes`,
  `max_estimated_cost_usd`. Loop memeriksanya sebelum setiap panggilan
  model; saat batas tercapai loop berhenti dan melaporkan sisa batas
  serta host dalam scope yang belum diperiksa
  (`engagement.exhausted`).
- **Fan-out** (`runtime/fanout.py`) — saat `tasks.explore.fanout.enabled`
  dan scope proyek berisi lebih dari satu domain, explore menjalankan
  satu loop anak per host. Tiap anak punya cap step sendiri dan
  sub-budget tool call yang membebankan ledger engagement. Fact masuk ke
  graph pusat lewat sink executor yang sama; host yang tak terjangkau
  atau gagal dilaporkan dan task berstatus gagal-sebagian. Default
  sekuensial (`max_workers: 1`) karena executor dan prompt approval
  bersama belum dirancang untuk akses konkuren.
- **Checkpoint/resume** (`runtime/checkpoint.py`) — cursor JSON atomik
  (messages, step, usage, ledger). Ditulis setelah setiap respons tool.
  Resume melanjutkan counter dan tidak menambahkan ulang system/task
  prompt.

Sketsa konfigurasi:

```yaml
tasks:
  explore:
    native: true
    tools_enabled: [http_probe, crawl_site, browser_session, submit_result]
    tool_risk_tiers:
      crawl_site: 1
    engagement:
      max_total_tool_calls: 200
      max_wall_clock_minutes: 45
      max_estimated_cost_usd: 3.0
    checkpoint_path: /tmp/frex/engagement-checkpoint.json
    resume_from_checkpoint: true
    fanout:
      enabled: true          # butuh scope multi-domain
      max_hosts: 8
      max_workers: 1         # sekuensial kecuali tool dipastikan aman paralel
      per_host_max_steps: 10
      per_host_tool_calls: 20
```

## Verifikasi live (2026-11-27)

Native explore dijalankan end-to-end lewat gateway OpenAI-compatible
9router dengan model open-weight `oc/hy4-flash-free`, container
`python:3.12-slim`, dan `network_mode: host`. Tidak ada provider fake di
jalur ini.

Hasil proyek `proj_001`, intent `i001`:

- `run_006` (`explore`/`execute`) sukses dalam 2 langkah, 6577 token
  masuk dan 105 token keluar, biaya 0 (model gratis).
- Model memanggil `run_command` (`echo FREX_LIVE_OK`) lalu
  `submit_result`; output container menjadi fakta `f001` =
  `FREX_LIVE_OK` dengan `created_by_run=run_006`.
- Intent `i001` dikonklusikan ke `f001`; status fakta tetap
  `hypothesis` sampai ada verifikasi terpisah.
- Urutan event: `task.started` → `tool.started` → `tool.output` →
  `tool.started` → `tool.output` → `task.finished`.
- Run ulang dengan `max_tokens`/`temperature` aktif (proyek `proj_002`)
  juga sukses: `run_002`, 2 langkah, 2612 token masuk, 116 token keluar,
  fakta `f001` = `FREX_LIVE_OK_2`.

Live run ini menemukan tiga bug yang tidak tertangkap unit test dan sudah
diperbaiki: urutan argumen registry/project di scheduler, phase
`task_runs` yang tidak valid (422 sehingga run tidak tercatat), dan wire
format tool call/result yang ditolak gateway. Review lanjutan menemukan
`max_tokens`/`temperature` dari config tidak pernah dikirim; sudah
diperbaiki dan diuji live lewat proyek `proj_002`. Container E2E dengan
image worker upstream juga lulus lokal pada 2026-11-27 (`FREX_E2E=1`);
CI tetap opt-in karena image berukuran 15 GB. Workflow container juga
membangun dan mempublikasikan
`ghcr.io/net1nfect/frex-worker-container:latest` (pull anonim
terverifikasi); E2E di atas memakai image upstream. Yang belum
diverifikasi: vLLM atau Ollama self-hosted secara langsung.
