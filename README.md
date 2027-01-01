# WoW X → Discord feed (#wow-shit)

Automatically posts new X (Twitter) posts from **@wowForeverInfo** and **@Razmosis** into your **#wow-shit** Discord channel.

- **100% free**: runs on GitHub Actions' free minutes. No servers, no paid APIs.
- **No installs**: plain Python 3, nothing to `pip install`.
- **No duplicates, no flood**: it remembers what it already posted in `state.json`. The first run only "learns" the current tweets and posts nothing old.
- **Rich previews**: each tweet is posted as a `https://fxtwitter.com/<handle>/status/<id>` link, so Discord shows the full post with images/video.

---

## Setup (about 5 minutes)

### 1. Create a free GitHub repository
1. Sign in at <https://github.com> (free account is fine).
2. Click **+** (top right) → **New repository**.
3. Name it something like `wow-x-to-discord`. **Public** or **Private** both work.
4. Click **Create repository**.

### 2. Upload these files
1. Unzip `wow-x-to-discord.zip` on your computer.
2. On the new repo page, click **uploading an existing file** (or **Add file → Upload files**).
3. Drag in **everything** from the unzipped folder: `feed_to_discord.py`, `handles.txt`, `state.json`, `README.md`, and the `.github` folder.
   - Make sure the `.github/workflows/x-to-discord.yml` file ends up in the repo. If dragging the folder doesn't include it, use **Add file → Create new file**, type `.github/workflows/x-to-discord.yml` as the name, and paste that file's contents in.
4. Click **Commit changes**.

### 3. Get the #wow-shit webhook URL from Discord
1. In Discord, hover over **#wow-shit** → click the **gear icon** (Edit Channel).
2. Go to **Integrations → Webhooks → New Webhook**.
3. (Optional) name it e.g. "WoW Forever X".
4. Click **Copy Webhook URL**. Keep it private: anyone with it can post in that channel.

### 4. Add the webhook as a GitHub secret
1. In your GitHub repo: **Settings → Secrets and variables → Actions**.
2. Click **New repository secret**.
3. Name: `DISCORD_WEBHOOK_URL` (exact spelling).
4. Secret: paste the webhook URL → **Add secret**.

### 5. Allow the workflow to save its progress
1. In the repo: **Settings → Actions → General**.
2. Scroll to **Workflow permissions** → choose **Read and write permissions** → **Save**.

### 6. Run it once to initialize
1. Open the **Actions** tab. If asked, click **"I understand my workflows, go ahead and enable them"**.
2. Click **X to Discord (#wow-shit)** on the left → **Run workflow** → **Run workflow**.
3. Wait ~30 seconds and refresh. A green check means it worked.
   - The first run **posts nothing**. It just records the latest tweets of each handle in `state.json`.
   - After that, it checks every 15 minutes and posts only brand-new tweets.

That's it! 🎉

---

## Adding or removing handles later
1. Open `handles.txt` in GitHub → click the **pencil** icon.
2. Add a handle on a new line (no @), or delete a line to remove it.
3. **Commit changes**. A new handle is initialized quietly on its first run, then posts new tweets.

## Options
In `.github/workflows/x-to-discord.yml`:
- **Private repo?** Change `'*/15 * * * *'` to `'*/30 * * * *'` to stay under GitHub's 2,000 free minutes/month.
- `INCLUDE_RETWEETS: "true"`: also post retweets (default off).
- `INCLUDE_REPLIES: "true"`: also post replies (default off). Replies are only reliably detected when a backup feed is used; the main FixTweet feed doesn't label them.

## Good to know
- GitHub can start scheduled runs a few minutes late, so posts may arrive up to ~15–30 minutes after the tweet.
- GitHub pauses scheduled workflows after **60 days with no activity** in the repo. If posts stop after a long quiet period, open the **Actions** tab and re-enable the workflow (the bot's own `state.json` commits usually keep it active).
- Tweet sources are free public feeds tried in order: nitter.mizuki.st → nitter.ip6arpa.uk → fxtwitter.com → nitter.netbub.com → xitter.cf → xcopy.uk. If one is down or stale, the next is used automatically.
- If every source fails for a handle, the run logs a warning and leaves that handle's state unchanged. Each channel's workflow fails only after 8 consecutive runs with feed failures; a run that fetches every handle resets the count.
- If something looks wrong, open **Actions → the latest run → post** to read the log.
