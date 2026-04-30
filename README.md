# AYON ↔ Google Sheets Sync — Quickstart

## 1. Install dependencies

```bash
pip install -r requirements.txt
```

---

## 2. Google Service Account setup (one-time)

1. Go to **Google Cloud Console** → APIs & Services → **Enable** the Google Sheets API and Google Drive API.
2. Create a **Service Account** (APIs & Services → Credentials → Create Credentials → Service Account).
3. Under the account's **Keys** tab → Add Key → JSON. Save the downloaded file as `credentials.json` in this folder.
4. Open your Google Sheet, click **Share**, and add the service account email (looks like `xxx@project.iam.gserviceaccount.com`) as **Editor**.
5. Copy the Sheet ID from the URL (`/spreadsheets/d/<THIS PART>/edit`) into `config.yaml → google → spreadsheet_id`.

---

## 3. Edit config.yaml

```yaml
ayon:
  server_url: "https://your-ayon-server.com"
  api_key: "your-ayon-api-key"          # AYON → Settings → Users → API Keys
  project_name: "my_project"

google:
  credentials_file: "credentials.json"
  spreadsheet_id: "1BxiMVs0XRA..."

roles:
  producer:
    emails: [producer@studio.com]
    columns: all
  artist:
    emails: [artist@studio.com]
    columns: [status]
```

---

## 4. Run

### First-time setup (creates tabs, dropdowns, role protections)
```bash
python ayon_sheets.py setup
```

### Push AYON data → Sheets (one shot)
```bash
python ayon_sheets.py push
```

### Pull Sheet edits → AYON (one shot)
```bash
python ayon_sheets.py pull
```

### Full bidirectional sync (one shot)
```bash
python ayon_sheets.py sync
```

### Auto-sync every 30 seconds (runs until Ctrl+C)
```bash
python ayon_sheets.py watch
```

### Auto-sync with a custom interval
```bash
python ayon_sheets.py watch --interval 60
```

---

## 5. Sheet structure

| Tab name      | Contents                                  |
|---------------|-------------------------------------------|
| Character     | All Character folders + their attributes  |
| Prop          | All Prop folders                          |
| Environment   | All Environment folders                   |
| Sequence      | All Sequences                             |
| _meta         | Hidden sync state (do not edit)           |

Each tab has:
- **Frozen header row** (bold, grey)
- **Status column** with a dropdown of valid AYON statuses
- **Status colour coding** per row (green = Done, red = Blocked, etc.)
- **Protected columns** — only the roles you configured can edit them

---

## 6. Environment variable overrides (optional, for CI/CD)

```bash
export AYON_SERVER_URL="https://your-server.com"
export AYON_API_KEY="your-key"
export GOOGLE_CREDENTIALS_FILE="/secure/path/credentials.json"
export GOOGLE_SPREADSHEET_ID="1BxiMVs..."
python ayon_sheets.py watch
```

---

## 7. Tips

- **Add new folder types**: just add them to `config.yaml → sync → folder_types` and re-run `setup`.
- **Custom attributes**: fetched automatically from your AYON project schema — no config needed.
- **Watch interval**: default 30s. Increase it if you hit Google API rate limits (60 req/min).
- **Credentials security**: keep `credentials.json` out of git. Add it to `.gitignore`.
