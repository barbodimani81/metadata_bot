# Telegram metadata cleaner

Send the original image or video as a **File / Document** to avoid Telegram compression. The bot returns a cleaned document with the original filename. When Telegram omits the filename, the bot uses `cleaned` with the detected extension. A small progress bar in each file's status message shows when the bot is receiving, cleaning, or sending it. Use one running bot instance per token.

Send any number of supported files, including Telegram albums. Each file gets its own reply as soon as it finishes. Both modes process multiple files in parallel and queue the rest in memory. By default the bot uses one slot per detected CPU, with at least two slots. To change that limit, set a positive integer such as `MAX_CONCURRENT_FILES=8` in `.env` and recreate the bot container. Available temporary storage can reduce the number running at once.

| Mode | Incoming limit | Credentials |
| --- | --- | --- |
| Large files, `compose.large.yml` | 2,000 MB by default | Bot token, Telegram API ID and API hash |
| Hosted, `docker-compose.yml` | 20 MB | Bot token |

## Deploy with large files

Use an always-on Linux server with Docker Engine and the Compose v2 plugin. The server needs outbound access to Telegram, including its data centers for the local Bot API. The containers use a private Docker network. No inbound port, domain or webhook is required.

Allow at least 10 GB of free disk for large jobs plus space for Docker and Telegram's cache. The bot budgets three times each active file's size and keeps 100 MB free. A single 2,000 MB file requires at least 6.1 GB available in the shared volume.

1. Get a fresh bot token from [@BotFather](https://t.me/BotFather). Revoke the token exposed in the original ZIP if still active. Sign in to [my.telegram.org](https://my.telegram.org), open **API development tools** and create or select an application to obtain the numeric API ID and API hash. Keep all three credentials private.

2. Extract this ZIP into a fresh directory on the server, then create the configuration.

   ```sh
   unzip metadata_bot_large.zip
   cd metadata_bot
   docker compose version
   test -f .env || install -m 600 .env.example .env
   nano .env
   ```

   Fill in the following values. If updating an existing installation, retain the current valid token in .env and add the missing fields.

   ```dotenv
   BOT_TOKEN=replace_me
   TELEGRAM_API_ID=
   TELEGRAM_API_HASH=
   MAX_FILE_MB=2000
   ```

   Set `MAX_FILE_MB` to any whole number from 1 through 2000. MB here means 1,000,000 bytes. The local Bot API allows unrestricted downloads and uploads up to 2,000 MB. If remuxing puts the result over that upload limit, the bot declines the output to preserve quality. [Telegram Bot API limits](https://core.telegram.org/bots/api#using-a-local-bot-api-server)

3. Build and run the offline tests. They require no Telegram connection.

   ```sh
   docker compose -f compose.large.yml build
   docker compose -f compose.large.yml run --rm --no-deps bot python -m unittest discover -s tests -v
   ```

4. **Only when moving an existing bot from the hosted API**, stop the old polling process on its server first. If the old bot used Compose, run `docker compose down` from its old installation directory. For a bot with a previous webhook, remove the webhook first. From the new directory, run this one-time migration command before launching the local API.

   ```sh
   docker compose -f compose.large.yml run --rm --no-deps bot python bot.py --logout-cloud
   ```

   Skip this step for a brand-new token that has never used the hosted API, and for routine restarts of the local setup. Telegram permits an immediate local login and blocks cloud login for ten minutes after logout. [Telegram migration instructions](https://core.telegram.org/bots/api#logout)

5. Start both services and verify them.

   ```sh
   docker compose -f compose.large.yml up -d
   docker compose -f compose.large.yml ps
   docker compose -f compose.large.yml logs --tail=30 bot
   ```

   The API should show **healthy**. Send `/start` and check the stated limit, then send a 25–30 MB video as a document. The bot should return a cleaned document. Use `/stop` to cancel all your queued and processing files. An upload already under way can still finish. Files sent after `/stop` start a new batch.

6. For updates or limit changes, run `docker compose -f compose.large.yml up -d --build`. To stop both services, run `docker compose -f compose.large.yml down`. Keep the volume when restarting to retain the Telegram session. The restart policy starts both services when Docker starts after a reboot.

## Hosted mode

For a fresh hosted deployment, fill only BOT_TOKEN in .env and run `docker compose up -d --build`. The hosted Bot API limits downloads to 20 MB regardless of MAX_FILE_MB. For files above that limit use the large-file deployment throughout. An **Unauthorized** error usually indicates a token issue. **Conflict** can mean a second instance is polling with the same token.

## Storage and privacy

The large-file setup runs Telegram's Bot API server from the [aiogram image](https://github.com/aiogram/telegram-bot-api) with local file access. Both containers use the same disk volume. The bot removes its per-job directory after processing. Telegram's local server independently manages a persistent session and cache, which can retain downloaded media. Protect this volume, monitor free space and keep it out of source control. Hosted mode uses temporary memory-backed storage. The original upload remains in the Telegram chat.

## What gets cleaned

- **JPEG, PNG/APNG and WebP**. The cleaner removes supported descriptive metadata containers, including XMP, EXIF comments, PNG generation parameters and embedded C2PA manifests. JPEG editing preserves the compressed image data. PNG and WebP cleaning copies image and animation chunks directly. The bot checks an image-data hash before returning the output and preserves supported orientation and color information. It adds no camera identity or capture date.
- **MP4, M4V, MOV, MKV and WebM**. FFmpeg remuxes supported video, audio and subtitle streams with stream copy. The bot strips container, stream and chapter descriptive tags, preserves track languages and checks compressed-stream hashes and presentation properties. A container can become smaller when metadata is removed.
- The cleaner also removes ordinary descriptive metadata, such as captions or camera details. Files are processed even when an AI keyword is absent. A final ExifTool scan checks for recognized provenance metadata. Unknown PNG/WebP chunks, recognized motion or gain-map images, videos with auxiliary tracks, and files that fail preservation checks are declined.
- The scope is embedded metadata. Visible logos, watermarks encoded in pixels or audio, and generator data embedded inside codec packets are outside that scope. The original upload remains in the Telegram chat.
