# VibeX

Developed by WizardOG.

VibeX plays uploaded audio in Discord and gives your voice channel a neon playback panel with buttons for pause, resume, vote skip, shuffle, repeat, and disconnect. The panel updates when tracks advance or listeners change a setting.

## Run on Linux or macOS

Use Python 3.12 or newer, FFmpeg 7 or newer with the `fd` protocol and `libopus` encoder, and the Opus shared library. On Debian 13 the system packages are `ffmpeg` and `libopus0`. The host needs outbound Discord gateway and voice connectivity, including UDP for voice.

1. Create an application at the [Discord Developer Portal](https://discord.com/developers/applications). On its **Bot** page, generate a token. Keep it in your local `.env` file.
2. Under **Installation**, enable **Guild Install** and select the `bot` and `applications.commands` scopes. Give the bot **View Channel**, **Send Messages**, **Embed Links**, **Connect**, and **Speak** permissions. Install it in your server with the portal’s install link. On the **Bot** page, enable **Message Content Intent** under **Privileged Gateway Intents**. VibeX needs it to read `vb` commands.
3. From the extracted project directory, run:

   ```sh
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt
   cp .env.example .env
   ```

4. Set `DISCORD_TOKEN` in `.env`. For a first run, optionally set `DISCORD_TEST_GUILD_ID` to your server ID to register commands in that server. With this field blank, the bot registers commands globally.
5. Run `python bot.py`. Keep the process running while listeners use the bot.

## Play music

Join a regular voice channel, then use `/play` with a file or send `vb play` with an audio attachment in the same message. VibeX joins your voice channel and posts the control panel. Use `/help` or `vb help` to list commands.

| Slash | Prefix | Behavior |
| --- | --- | --- |
| `/play file` | `vb play` + attachment | Queues MP3, WAV, FLAC, OGG, Opus, M4A, or AAC up to 20 MiB. Plays the first 20 minutes per file. |
| `/queue` | `vb queue` | Shows the active track and upcoming queue. |
| `/effect profile` | `vb effect Night Drive` | Selects Studio, Deep Bass, Night Drive, Orbital, or Voice Focus for the next track start. |
| `/volume percent` | `vb volume 70` | Sets output from 0 to 100 percent immediately. |
| `/pause` | `vb pause` | Toggles pause and resume. |
| `/skip` | `vb skip` | Skips with a strict majority of human listeners. The requester and members with Manage Server can skip immediately. |
| `/shuffle` | `vb shuffle` | Shuffles upcoming tracks. |
| `/repeat` | `vb repeat` | Cycles through Off, Track, and Queue. |
| `/disconnect` | `vb disconnect` | Ends the session. This requires Manage Server when multiple people are listening. |
| `/help` | `vb help` | Lists slash and prefix commands. |

Each server gets a separate session with room for 30 upcoming tracks. Playback controls require you to be in the bot’s voice channel. The bot leaves after roughly three minutes without an upcoming track or human listeners. Sessions and temporary audio are cleared on shutdown. Playback sources are Discord audio attachments.

If slash commands are missing, verify the installation scopes and test server ID. If the bot joins but stays silent, check Speak permission, the host’s voice UDP connectivity, and the FFmpeg and Opus setup.
