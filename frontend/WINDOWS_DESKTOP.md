# SwiftBolt ML — Windows Desktop App (Tauri v2)

SwiftBolt ML for Windows packages the React + TradingView Lightweight Charts frontend (`frontend/`) into a native Windows desktop application using **Tauri v2** and Microsoft Edge WebView2 (producing `.msi` and NSIS `-setup.exe` installers).

## Prerequisites (Windows 10 / 11)

1. **Node.js 22+** (`node --version`)
2. **Rust toolchain** via [rustup](https://rustup.rs/) (MSVC target `x86_64-pc-windows-msvc`)
3. **Visual Studio C++ Build Tools** (Desktop development with C++ workload)
4. **WebView2 Runtime** (preinstalled on Windows 11 and most Windows 10 systems; embedded bootstrapper is configured in `src-tauri/tauri.conf.json`)

## Configuration

Copy `.env.example` to `.env` inside `frontend/`:

```powershell
cd frontend
Copy-Item .env.example .env
```

Set your Supabase project URL and anon key:

```env
VITE_SUPABASE_URL=https://<your-project>.supabase.co
VITE_SUPABASE_ANON_KEY=<your-anon-key>
VITE_API_URL=http://localhost:8000
```

## Run in Development Mode

```powershell
cd frontend
npm install
npm run tauri:dev
```

## Build Windows Installers (`.msi` and `-setup.exe`)

```powershell
cd frontend
npm install
npm run tauri:build
```

Installers are generated at:
- `frontend/src-tauri/target/release/bundle/msi/SwiftBolt ML_1.0.0_x64_en-US.msi`
- `frontend/src-tauri/target/release/bundle/nsis/SwiftBolt ML_1.0.0_x64-setup.exe`

## Automated CI Builds

The `.github/workflows/build-windows.yml` workflow builds both Windows installers on `windows-latest` whenever `frontend/` changes (or via manual `workflow_dispatch`) and uploads them under the `swiftbolt-ml-windows-installers` workflow artifact.
