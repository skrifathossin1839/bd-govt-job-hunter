# BD Govt Job Circular Hunter

Automated **SSC-level** Bangladesh government job monitor for [`alljobs.teletalk.com.bd`](https://alljobs.teletalk.com.bd/jobs?keyword=&orgid=1), using multimodal Gemini vision (`gemini-3.5-flash`), 3-layer PDF deduplication, a mobile-friendly Bengali dashboard, and free daily GitHub Actions runs (**9:00 AM BST**).

## 1. Local Setup

```bash
pip install -r requirements.txt
cp .env.example .env   # Windows PowerShell: Copy-Item .env.example .env
```

Fill in `.env` (never committed — already in `.gitignore`):

```env
GEMINI_API_KEY=your_key_here
# Optional: override model (default: gemini-3.5-flash)
# GEMINI_MODEL=gemini-3.5-flash
# Optional: Telegram alerts
# TELEGRAM_BOT_TOKEN=your_bot_token
# TELEGRAM_CHAT_ID=your_chat_id
```

Edit [config/requirements.json](config/requirements.json) to set your matching phrases, `home_district`, `home_upazila`, and `filter_mode` (`"highlight"` or `"only_eligible"`).

Run locally:

```bash
python scraper/main.py --mode daily --dry-run   # Test fetch & dedup only
python scraper/main.py --mode backfill          # First-time scan of all Live Jobs
python scraper/main.py --mode daily             # Posted Today scan
python -m http.server 8000                      # Open http://localhost:8000/dashboard/
```

## 2. Push to GitHub & Deploy (Zero Cost)

1. **Initialize & push** (double-check `.env` is NOT staged):
   ```bash
   git init
   git add .
   git status   # Confirm .env and *.pdf are NOT listed!
   git commit -m "Initial commit: BD Govt Job Circular Hunter"
   git branch -M main
   git remote add origin https://github.com/<USERNAME>/<REPO>.git
   git push -u origin main
   ```

2. **Add GitHub Secrets** — go to **Settings → Secrets and variables → Actions → New repository secret**:
   - `GEMINI_API_KEY` *(required)*
   - `TELEGRAM_BOT_TOKEN` *(optional)*
   - `TELEGRAM_CHAT_ID` *(optional)*

3. **Enable Action Write Permission** — **Settings → Actions → General → Workflow permissions**:
   - Select **Read and write permissions** → **Save**.

4. **Enable GitHub Pages** — **Settings → Pages**:
   - Source: **Deploy from a branch** → Branch: **`main`** / **`/(root)`** → **Save**.
   - Live dashboard URL: `https://<USERNAME>.github.io/<REPO>/` (redirects automatically to `/dashboard/`).

5. **First Run (Backfill):**
   - Go to **Actions → Daily BD Govt Job Scan → Run workflow**.
   - Pick `mode = backfill` (optionally set `max_new_pdfs`, e.g. `10`, to stay comfortably inside free-tier rate limits).
   - After that, the cron schedule (`0 3 * * *` UTC = **9:00 AM BST**) scans Posted Today automatically every 24 hours and commits updated `data/*.json`.

## 3. Optional Telegram Alert Setup

1. Message `@BotFather` on Telegram → `/newbot` → copy the **Bot Token**.
2. Send any message to your new bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` to copy your **Chat ID**.
3. Add both to `.env` (local) and GitHub Secrets (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).
