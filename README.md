# Form Submitter

Finds the contact form on each website in a CSV, fills it in with your details and message, and records what happened. It runs in the background on your Mac.

By default it does a **dry run**: it fills each form and saves a screenshot, but does not press submit. Check the screenshots, then switch to live mode when you're happy.

## Setup (once)

1. Open Terminal and go to this folder, for example:
   `cd ~/form-submitter`
2. Run:
   `./setup.sh`
   This creates a private Python environment, installs what's needed, and downloads Chromium. If macOS says Python isn't installed, install Python 3 from python.org first.
   If macOS blocks the script, run `chmod +x setup.sh run.sh gui.sh` and try again.

## The app (Mac GUI)

The form submitter now has a desktop app with a liquid glass look. It drives the same form_submitter.py, so everything below still applies, and the command line keeps working.

**Open it:**

- **Double-click** "Form Submitter.app" in this folder. Keep it inside the form-submitter folder. The first time, if setup hasn't run yet, it opens Terminal and runs setup for you, then opens the app.
- Or double-click "Open Form Submitter.command" (opens Terminal and starts the app).
- Or in Terminal: ./gui.sh

If macOS says the app or script "can't be opened" because it is from the internet, right-click it and choose **Open**, or run this in the folder: chmod +x gui.sh "Open Form Submitter.command" "Form Submitter.app/Contents/MacOS/FormSubmitter"

The app opens in its own window using the Mac's built-in WebKit (pywebview). If that isn't available it opens a Chrome/Edge app window, or your browser, at a local address (http://127.0.0.1:..., only reachable on your Mac). Closing the window quits the app.

**What you can do in the app:**

- **Website list:** click **Choose…** to pick your CSV (the Google Maps scraper output works), or drag a CSV onto the drop area.
- **Pitch column:** shows which CSV column will be used as each site's pitch (see "Unique pitch per site" below). You can pick another column or turn CSV pitches off.
- **Your details** and **Default message:** edit your name, email, phone, company, website, address fields, subject and message, with the same placeholders as config.yaml. **Save settings** writes them to config.yaml. Starting a run also saves them.
- **Preview messages:** shows the exact subject and message each site will get, and whether it comes from the CSV pitch or the default message.
- **Dry run / Live · send:** a switch at the top right. **Dry run is always selected when the app opens.** The pill in the title bar and the panel say clearly whether the run will only fill forms or will actually send. Live mode asks you to confirm before it starts, and turns the button red.
- **Captcha sites:** "Skip and list them" or "Manual: I solve it myself". Captchas are never solved automatically.
- **Limit** and **Resume** (skip sites already done).
- **Proxies (optional):** a collapsible section under the default message. Paste proxies one per line (`http://host:port`, `http://user:pass@host:port`, `socks5://host:port`), and/or pick a proxy file with **Choose…** (one proxy per line; blank lines and `#` comments are ignored). The badge shows how many proxies are loaded. Proxies are rotated per site. Usernames and passwords in the proxy URL are passed to the browser correctly.
- **Speed & pacing:** a collapsible section with *Sites at the same time* (concurrency), the min/max delay between sites, page load timeout, confirmation wait, and *Skip images & fonts* (faster). **Save settings** (or starting a run) writes these and the proxies to `config.yaml` and keeps its comments.
- **Start / Stop.** Stop ends the run; results saved so far are kept, and Resume continues later.
- **Progress:** a progress bar, counts per status, and a table with each site's status, whether it used the CSV pitch or the default, details, and a **Screenshot** link.
- **Results:** buttons to open the results CSV, the screenshots folder, captcha_sites.csv, or the project folder.

Each run from the app uses a copy of your settings in results/gui_runs/, so the dry run / live choice in the app never changes dry_run in config.yaml.

## Your details and message

Open `config.yaml` in any text editor and fill in the `sender` section (your name, email, phone, company, website). Edit `subject` and `message`.

The message can use any column from your CSV in curly braces, for example `{name}`, `{category}`, `{address}`, `{phone}`. `{domain}` and `{city}` also work (city is guessed from the address if there's no city column). Your own details are `{sender_full_name}`, `{sender_company}`, `{sender_website}`, `{sender_email}`, `{sender_phone}`.

To rotate between different messages, add them under `message_variants`. `variant_mode` can be `rotate` or `random`.

If forms ask for your address, city, state or zip, fill those in under `sender`. Otherwise those required fields stay empty and the site may reject the form.

## Your list of websites

Save the Google Maps scraper output as `sites.csv` in this folder, or point to it with `--input path/to/file.csv`. The tool uses the `website` column (or `url` if there isn't one). Rows without a website are skipped, and the same domain is only contacted once.

## Unique pitch per site (from the CSV)

If your CSV has a pitch column, each site gets its own message from that row, so every pitch can be unique.

- pitch_column: auto (default) uses the first column named pitch, message, body, pitch_text, pitch_message, message_body, custom_message, custom_pitch, outreach_message, email_body or email_message (capitals, spaces, _ and - don't matter, so "Pitch" or "Pitch Text" work).
- Set pitch_column to a column name to use that column, or to none to always use the default message. From the command line: --pitch-column name, --pitch-column none.
- If a row's pitch is empty, that site gets the default message (or a message_variants entry).
- Placeholders such as {name}, {city} or {sender_full_name} also work inside a pitch.
- pitch_subject_column: auto does the same for the subject line, using pitch_subject, message_subject, subject_line or email_subject if present.
- In results/results.csv, message_variant is csv when the row's own pitch was used.

Example CSV:

    name,website,pitch
    Austin Plumbing Co,https://example.com,"Hi {name}, I noticed ..."
    Bella Salon,https://example.org,

Bella Salon has no pitch, so it gets the default message. The app shows which column it picked and how many rows have a pitch.

## Running it

Dry run (safe, nothing is submitted):

`./run.sh --dry-run`

Look at the screenshots in `screenshots/` and the results in `results/results.csv`.

Live run (actually submits forms):

`./run.sh --live`

Useful options:

- `--headed` shows the browser window, handy for debugging.
- `--limit 20` only does 20 sites this run.
- `--input file.csv` uses a different list.
- `--captcha-mode manual` turns on the manual captcha mode (see below).

To stop a run, press Control+C. Results saved so far are kept.

## Results

`results/results.csv` gets one row per site as it goes:

| column | meaning |
|---|---|
| url | the website from your CSV |
| business_name | business name |
| contact_page_url | the page where the form was found |
| status | see below |
| fields_filled | which fields were filled |
| error | details, e.g. why it failed or what the site said |
| screenshot | screenshot of the filled form or the result |
| timestamp | when it was processed |

Statuses:

- `dry_run`: form found and filled, not submitted.
- `success_confirmed`: submitted and the site showed a thank-you / confirmation.
- `submitted`: submit was clicked, but no confirmation could be detected. Check the screenshot.
- `captcha_skipped`: the form has a CAPTCHA, so it was skipped.
- `no_form`: no contact form found.
- `error`: site didn't load, blocked, or the site reported an error.

**Resume:** running again skips sites (and domains) already in the results file. In live mode, sites that were only dry-run before are done again. To retry failed sites, add `error` to `retry_statuses` in config.yaml.

## CAPTCHAs

The tool never solves CAPTCHAs automatically.

- `captcha_mode: skip` (default): forms with a CAPTCHA are filled for the screenshot, not submitted, and marked `captcha_skipped`.
- `captcha_mode: manual`: when a CAPTCHA is found on a live run, the tool opens that site in a visible browser window, fills in the other fields, beeps and prints a message, and waits for **you** to solve the CAPTCHA (up to `manual_captcha_timeout` seconds, default 120). Once it sees the CAPTCHA is solved, it submits and checks the result. If you don't solve it in time, the site is marked `captcha_skipped`.
  With `manual_captcha_at_end: true` (default), all the captcha sites are saved for the end of the run, so the sites that don't need you finish first.
  Manual mode needs you at the Mac, so don't use it from the scheduled background job.

**Captcha list:** every site marked `captcha_skipped` is also written to `results/captcha_sites.csv` with the business name, URL, contact page, and the phone and email columns from your input CSV, so you can call or email them instead.

## Speed, proxies and limits

In `config.yaml`:

- `delay_min` / `delay_max`: random wait between sites, in seconds.
- `concurrency`: sites at the same time (default 1).
- `max_sites`: stop after this many sites per run (0 = no limit).
- `proxies`: optional list like `"http://user:pass@host:port"`, rotated per site.
- `proxy_file`: optional text file with more proxies, one per line (blank lines and `#` comments ignored). Merged with `proxies`.

## Running in the background on a schedule (optional)

`launchd/com.drvn.formsubmitter.plist` is a template. Replace `/Users/USER/form-submitter` with your folder path, then:

`cp launchd/com.drvn.formsubmitter.plist ~/Library/LaunchAgents/`
`launchctl load ~/Library/LaunchAgents/com.drvn.formsubmitter.plist`

It is set to a dry run every day at 9:00. Only change it to `--live` once you're happy with the dry runs. To stop it: `launchctl unload ~/Library/LaunchAgents/com.drvn.formsubmitter.plist`.

To run in the background right now without a schedule: `nohup ./run.sh --dry-run > results/run.log 2>&1 &`

## Testing on your own computer

`python3 tests/local_sites.py` serves six fake test sites on http://127.0.0.1:8765 (normal form, JS form with honeypot, captcha form, newsletter-only site, error form, manual-captcha form). Submissions are logged to `tests/submissions.jsonl`.

## Notes

- Field matching is based on field names, labels and placeholders, so unusual forms can be mapped wrong. Always check dry-run screenshots before a live run.
- Some sites block automated browsers or show bot checks; those are recorded as `error`.
- Only contact businesses in a way you're comfortable with, and respect sites that ask not to be contacted.
