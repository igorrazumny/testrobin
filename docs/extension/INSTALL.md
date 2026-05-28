# TestRobin — Tester install guide

Welcome. This guide walks you through installing the **TestRobin** Chrome extension (~30 seconds) so you can run the AI-driven test suite against the demo demo page.

## What you're installing

A purpose-built Chrome extension that drives a browser tab through a scripted demo test sequence. The extension talks to a backend hosted at `testrobin.9robots.ai` (already running — no setup needed on your side).

When the extension is active you'll see a yellow banner at the top of the test window:

> **TestRobin started debugging this browser. [Cancel]**

That banner is normal — it's Chrome telling you the extension is using DevTools to dispatch clicks and read screenshots. Do **not** click Cancel; doing so stops the test run.

## Install — 5 steps

1. **Unzip** this archive — you should now have a folder named `testrobin-<version>/` containing `manifest.json`, this `INSTALL.md`, and the extension's assets all at the top level.
2. Open Chrome and visit **`chrome://extensions`**.
3. In the top-right of that page, **toggle "Developer mode" on**.
4. Click **"Load unpacked"** (top-left, appears after Developer mode is on).
5. In the file picker, select the **unzipped folder itself** (the `testrobin-<version>/` folder — the one containing `manifest.json`). Pick the folder; do not double-click into it first.

You should now see a card titled **"TestRobin"** on the extensions page. That's it.

## Run a test

1. Visit the demo page (URL provided separately by your contact).
2. Pick the **demo v3** test from the dropdown.
3. Click **Run**.

A new browser window will open and the extension will start driving it. The yellow "TestRobin started debugging this browser" banner will appear at the top — that's expected.

Test progress shows in the demo page as each step completes. At the end you'll see a pass/fail summary.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| "Load unpacked" button is greyed out | Developer mode not toggled | Flip the toggle in the top-right of `chrome://extensions` |
| Extension loads but the demo page says "extension not connected" | Extension's connection to backend hasn't established yet | Wait 5 s; click Run again |
| Test window keeps closing on its own | Banner's **Cancel** button was clicked | Don't click Cancel on the yellow banner — that aborts the run. Restart by clicking Run again. |
| All test steps fail at step 1 (navigation) | Network firewall blocking `*.run.app` or `testrobin.9robots.ai` | Forward to your contact — they'll relay to the team |

<!-- NOTE: claims in the section below describe the intended behavior. Before
     handing INSTALL.md to a tester whose security team will scrutinize the
     wording, verify each bullet against the deployed Cloud Run revision's
     actual behavior. -->

## What the extension does (for your security team if asked)

- **Permissions requested:** `activeTab`, `debugger`, `scripting`, `storage`, `tabs`, and `<all_urls>` host access. The `<all_urls>` host permission is needed so the extension can drive whatever URL the test script visits. In practice the current demo test only visits a single Google Forms URL.
- **`debugger` permission** is what lets the extension dispatch real mouse clicks and keyboard events to the test page — that's why Chrome shows the yellow banner. Without this, the test couldn't run.
- **No data leaves your machine** other than (a) screenshots of the test window sent to `testrobin.9robots.ai` for the AI model to look at, and (b) the AI's chosen click coordinates coming back. No cookies, no clipboard, no page contents from non-test tabs.
- **The extension only acts on the test window** the demo opened. It does not read or modify your other Chrome tabs.

## Uninstalling

`chrome://extensions` → find the **TestRobin** card → click **Remove**.

That fully removes the extension and revokes all its permissions.

---

Questions or issues — reply to whichever email delivered this archive.
